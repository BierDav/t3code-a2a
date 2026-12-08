"""The A2A side: an AgentExecutor that starts work in T3, and a Tracker that
follows the T3 run and writes the A2A task's state, result and artifacts.

execute() only launches (or messages) the T3 thread and records the task as
WORKING, so no A2A request waits for a T3 run. The Tracker long-polls
t3_thread_wait in the background and writes every later state straight to the
task store, which `tasks/get` reads. Its bookkeeping is in SQLite, so after a
restart it picks up the tasks that were still running.

State mapping (T3 run status -> A2A task state):
  preparing / queued / starting / running -> working
  waiting (a question or a permission approval) -> input-required
  completed -> completed (reply text, structured output, files in out/)
  failed / rolled_back -> failed
  interrupted / cancelled -> canceled
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import (
    Artifact,
    Message,
    Part,
    Role,
    Task,
    TaskState,
    TaskStatus,
)
from a2a.utils.constants import TERMINAL_TASK_STATES
from a2a.utils.errors import InvalidParamsError
from google.protobuf import json_format

from . import t3 as t3mod
from .config import Config
from .files import SavedFile, TaskFolder
from .mcp_client import McpAuthError, McpError
from .messages import InputError, build_prompt, data_part, parse_message
from .state import State, TaskRecord

log = logging.getLogger(__name__)

# Tasks are not scoped by caller: one bearer token, one owner.
STORE_CONTEXT = ServerCallContext()

AUTH_HINT = (
    "T3 Code rejected this bridge's sign-in (missing or expired). "
    "On the host, run `t3code-a2a login` and send the task again."
)


def agent_message(task_id: str, context_id: str, text: str, extra: list[Part] | None = None):
    parts = [Part(text=text)] if text else []
    parts += extra or []
    return Message(
        message_id=str(uuid.uuid4()),
        role=Role.ROLE_AGENT,
        task_id=task_id,
        context_id=context_id,
        parts=parts,
    )


def _t3_metadata(rec: TaskRecord) -> dict[str, Any]:
    meta: dict[str, Any] = {"threadId": rec.thread_id}
    if rec.run_id:
        meta["runId"] = rec.run_id
    if rec.link:
        meta["link"] = rec.link
    return {"t3": meta}


class TaskWriter:
    """Writes task updates straight to the store, one writer per task at a time."""

    def __init__(self, store: TaskStore) -> None:
        self.store = store
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def get(self, task_id: str) -> Task | None:
        return await self.store.get(task_id, STORE_CONTEXT)

    async def update(
        self,
        rec: TaskRecord,
        state: int,
        *,
        text: str = "",
        parts: list[Part] | None = None,
        artifacts: list[Artifact] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        async with self._locks[rec.task_id]:
            task = await self.store.get(rec.task_id, STORE_CONTEXT)
            if task is None:
                task = Task(id=rec.task_id, context_id=rec.context_id)
            elif task.status.state in TERMINAL_TASK_STATES:
                return False
            msg = agent_message(rec.task_id, rec.context_id, text, parts)
            status = TaskStatus(state=state)
            if msg.parts:
                status.message.CopyFrom(msg)
                task.history.append(msg)
            status.timestamp.FromDatetime(datetime.now(UTC))
            task.status.CopyFrom(status)
            for artifact in artifacts or []:
                task.artifacts.append(artifact)
            if metadata:
                current = (
                    json_format.MessageToDict(task.metadata) if task.HasField("metadata") else {}
                )
                current.update(metadata)
                task.metadata.Clear()
                task.metadata.update(current)
            await self.store.save(task, STORE_CONTEXT)
            return True


class Tracker:
    def __init__(self, cfg: Config, t3: t3mod.T3, state: State, writer: TaskWriter) -> None:
        self.cfg = cfg
        self.t3 = t3
        self.state = state
        self.writer = writer
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    def watch(self, task_id: str, *, delay: float = 0.5) -> None:
        running = self._tasks.get(task_id)
        if running and not running.done():
            return
        self._tasks[task_id] = asyncio.create_task(
            self._follow(task_id, delay), name=f"t3-follow:{task_id}"
        )

    async def resume(self) -> int:
        recs = self.state.active_tasks()
        for rec in recs:
            self.watch(rec.task_id, delay=0)
        return len(recs)

    async def aclose(self) -> None:
        self._closing = True
        for task in self._tasks.values():
            task.cancel()
        for task in self._tasks.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _follow(self, task_id: str, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        backoff = 1.0
        last: str | None = None
        while not self._closing:
            rec = self.state.get_task(task_id)
            if rec is None or rec.state not in ("working", "input-required"):
                return
            stored = await self.writer.get(task_id)
            if stored is not None and stored.status.state == TaskState.TASK_STATE_CANCELED:
                await self._interrupt(rec, "Canceled by the A2A client.")
                self.state.set_task_state(task_id, "canceled")
                return
            try:
                res = await self.t3.wait(
                    thread_id=rec.thread_id,
                    run_id=rec.run_id,
                    timeout_ms=self.cfg.t3.wait_timeout_ms,
                )
            except McpAuthError:
                log.error("task %s: %s", task_id, AUTH_HINT)
                await asyncio.sleep(60)
                continue
            except (McpError, OSError) as e:
                log.warning("task %s: t3_thread_wait failed: %s", task_id, e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1.0
            status = res.get("status")
            if res.get("runId") and not rec.run_id:
                rec.run_id = res["runId"]
                self.state.set_task_state(task_id, rec.state, run_id=rec.run_id)
            try:
                if status in t3mod.RUNNING or status == t3mod.WAITING:
                    # T3 keeps a run `running` while it waits for a permission
                    # approval; only the thread's pending requests show it.
                    questions, approvals, count = await self._pending(rec)
                    if count or status == t3mod.WAITING:
                        signature = repr((questions, approvals))
                        if rec.state != "input-required" or signature != last:
                            await self._input_required(rec, questions, approvals)
                        last = signature
                        await asyncio.sleep(self.cfg.t3.poll_interval_s)
                        continue
                    last = None
                    if rec.state != "working":
                        await self._set(
                            rec, "working", TaskState.TASK_STATE_WORKING, "Continuing in T3 Code."
                        )
                    if not res.get("timedOut"):
                        await asyncio.sleep(self.cfg.t3.poll_interval_s)
                elif status == t3mod.COMPLETED or (status == "idle" and rec.run_id is None):
                    await self._completed(rec, res)
                    return
                elif status in t3mod.FAILED:
                    text, _ = await self._reply(rec)
                    note = f"The T3 run ended as {status}."
                    await self._set(
                        rec, "failed", TaskState.TASK_STATE_FAILED, f"{note}\n\n{text}".strip()
                    )
                    return
                elif status in t3mod.STOPPED:
                    await self._set(
                        rec, "canceled", TaskState.TASK_STATE_CANCELED, f"The T3 run was {status}."
                    )
                    return
                elif status == "idle":
                    # A known run that the thread no longer reports: treat as done.
                    await self._completed(rec, res)
                    return
                else:
                    log.warning("task %s: unknown T3 status %r", task_id, status)
                    await asyncio.sleep(self.cfg.t3.poll_interval_s)
            except McpAuthError:
                log.error("task %s: %s", task_id, AUTH_HINT)
                await asyncio.sleep(60)
            except (McpError, OSError) as e:
                log.warning("task %s: following the T3 run failed: %s", task_id, e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _set(self, rec: TaskRecord, state_name: str, state: int, text: str, **kw) -> None:
        await self.writer.update(rec, state, text=text, metadata=_t3_metadata(rec), **kw)
        rec.state = state_name
        self.state.set_task_state(rec.task_id, state_name)

    async def _interrupt(self, rec: TaskRecord, reason: str) -> None:
        try:
            await self.t3.interrupt(rec.thread_id, run_id=rec.run_id, reason=reason)
        except McpError as e:
            log.warning("task %s: could not interrupt the T3 run: %s", rec.task_id, e)

    async def _pending(self, rec: TaskRecord) -> tuple[list[dict], list[str], int]:
        """Open questions, approval requests (their text) and the thread's pending count."""
        read = await self.t3.read(rec.thread_id, view="activity", limit=10, maxCharsPerItem=2000)
        count = int((read.get("thread") or {}).get("pendingRequestCount") or 0)
        approvals = [
            i.get("text") or i.get("title") or "a permission request"
            for i in read.get("items", [])
            if i.get("type") == "approval_request" and i.get("status") == "waiting"
        ]
        questions: list[dict[str, Any]] = []
        if count:
            with contextlib.suppress(McpError):
                questions = await self.t3.pending_requests(rec.thread_id)
        return questions, approvals, count

    async def _input_required(
        self, rec: TaskRecord, questions: list[dict], approvals: list[str]
    ) -> None:
        lines: list[str] = []
        parts: list[Part] = []
        if questions:
            lines.append("The agent in T3 Code asks:")
            for req in questions:
                for q in req.get("questions", []):
                    label = q.get("question") or q.get("header") or q.get("id")
                    opts = [o.get("label") for o in q.get("options", []) if isinstance(o, dict)]
                    lines.append(f"- {label}" + (f" (options: {', '.join(opts)})" if opts else ""))
            lines.append(
                "Reply in this task: a text reply is sent to the thread; to answer the "
                'question form exactly, send a data part {"requestId": ..., "answers": '
                "{questionId: answer}}."
            )
            parts.append(data_part({"pendingRequests": questions}))
        if approvals or not questions:
            where = f" ({rec.link})" if rec.link else ""
            lines.append(
                f"The T3 Code thread is waiting for a permission approval{where}. "
                "Approve or deny it in T3 Code; this task continues by itself."
            )
            lines += [f"- {a[:500]}" for a in approvals]
            parts.append(data_part({"pendingApprovals": approvals}))
        await self._set(
            rec,
            "input-required",
            TaskState.TASK_STATE_INPUT_REQUIRED,
            "\n".join(lines),
            parts=parts,
        )

    async def _reply(self, rec: TaskRecord) -> tuple[str, dict | None]:
        read = await self.t3.read(rec.thread_id, view="messages", limit=30, maxCharsPerItem=20000)
        text, item = t3mod.final_reply(read, rec.run_id)
        # Fetch the rest of a long reply (bounded).
        while (
            item
            and item.get("textTruncated")
            and item.get("nextTextOffset")
            and len(text) < 400_000
        ):
            more = await self.t3.read(
                rec.thread_id,
                itemId=item["itemId"],
                textOffset=item["nextTextOffset"],
                maxCharsPerItem=20000,
            )
            chunk, nxt = t3mod.final_reply(more, rec.run_id)
            if not chunk or nxt is None:
                break
            text += chunk
            item = nxt
        return text, item

    async def _completed(self, rec: TaskRecord, res: dict[str, Any]) -> None:
        text, _ = await self._reply(rec)
        output = res.get("output")
        if rec.output_schema is not None and output is None:
            with contextlib.suppress(McpError):
                again = await self.t3.wait(
                    thread_id=rec.thread_id, run_id=rec.run_id, timeout_ms=5000, until_output=True
                )
                output = again.get("output")
        folder = TaskFolder(self.cfg.tasks_dir, rec.task_id)
        files, skipped = folder.outputs(self.cfg.files.max_artifact_bytes)
        artifacts: list[Artifact] = []
        if text:
            artifacts.append(
                Artifact(
                    artifact_id=str(uuid.uuid4()),
                    name="response",
                    parts=[Part(text=text, media_type="text/markdown")],
                )
            )
        if output is not None:
            artifacts.append(
                Artifact(
                    artifact_id=str(uuid.uuid4()),
                    name="output",
                    description="Structured output (the requested outputSchema)",
                    parts=[data_part(output, media_type="application/json")],
                )
            )
        for f in files:
            artifacts.append(_file_artifact(folder, f))
        summary = text or "Done."
        if skipped:
            summary += "\n\nNot returned:\n" + "\n".join(f"- {s}" for s in skipped)
        if rec.output_schema is not None and output is None:
            summary += "\n\n(The run returned no structured output.)"
        await self._set(
            rec, "completed", TaskState.TASK_STATE_COMPLETED, summary, artifacts=artifacts
        )


def _new_task(
    context: RequestContext, state: int, msg: Message, metadata: dict[str, Any] | None = None
) -> Task:
    task = Task(id=context.task_id, context_id=context.context_id)
    if context.message is not None:
        task.history.append(context.message)
    task.history.append(msg)
    task.status.state = state
    task.status.message.CopyFrom(msg)
    task.status.timestamp.FromDatetime(datetime.now(UTC))
    if metadata:
        task.metadata.update(metadata)
    return task


def _file_artifact(folder: TaskFolder, f: SavedFile) -> Artifact:
    rel = f.path.relative_to(folder.output.resolve()).as_posix()
    return Artifact(
        artifact_id=str(uuid.uuid4()),
        name=rel,
        parts=[Part(raw=f.path.read_bytes(), media_type=f.media_type, filename=rel)],
    )


class T3Executor(AgentExecutor):
    def __init__(self, cfg: Config, t3: t3mod.T3, state: State, tracker: Tracker) -> None:
        self.cfg = cfg
        self.t3 = t3
        self.state = state
        self.tracker = tracker

    def _model_selection(self, requested: str | None) -> dict[str, Any] | None:
        models = self.cfg.models
        if requested:
            if requested not in models.allowed:
                allowed = ", ".join(sorted(models.allowed)) or "none"
                raise InputError(f"model {requested!r} is not allowed here (allowed: {allowed})")
            return models.allowed[requested]
        if models.default:
            return models.allowed[models.default]
        return None

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id
        context_id = context.context_id
        assert task_id and context_id
        current = context.current_task
        if current is not None and current.status.state in TERMINAL_TASK_STATES:
            raise InvalidParamsError(
                message="This task has finished; send a new message in the same context instead."
            )
        updater = TaskUpdater(event_queue, task_id, context_id)

        async def finish(state: int, text: str) -> None:
            msg = agent_message(task_id, context_id, text)
            if current is None:
                await event_queue.enqueue_event(_new_task(context, state, msg))
            else:
                await updater.update_status(state, message=msg)

        try:
            rec = await self._start(context, task_id, context_id)
        except InputError as e:
            await finish(TaskState.TASK_STATE_REJECTED, str(e))
            return
        except McpAuthError:
            await finish(TaskState.TASK_STATE_FAILED, AUTH_HINT)
            return
        except McpError as e:
            await finish(TaskState.TASK_STATE_FAILED, f"Could not start the work in T3 Code: {e}")
            return
        where = f" {rec.link}" if rec.link else ""
        msg = agent_message(task_id, context_id, f"Working in T3 Code thread{where}.")
        if current is None:
            await event_queue.enqueue_event(
                _new_task(context, TaskState.TASK_STATE_WORKING, msg, _t3_metadata(rec))
            )
        else:
            await updater.update_status(
                TaskState.TASK_STATE_WORKING, message=msg, metadata=_t3_metadata(rec)
            )
        self.tracker.watch(task_id)

    async def _start(self, context: RequestContext, task_id: str, context_id: str) -> TaskRecord:
        parsed = parse_message(context.message)
        existing = self.state.get_task(task_id)
        thread = self.state.context_thread(context_id)
        folder = TaskFolder(self.cfg.tasks_dir, task_id)
        folder.create()

        # Answering a pending question form exactly.
        if parsed.answers is not None:
            if not thread:
                raise InputError("There is no T3 thread in this context to answer.")
            request_id = parsed.request_id
            if not request_id:
                pending = await self.t3.pending_requests(thread[0])
                if len(pending) != 1:
                    raise InputError(
                        f"Name the requestId: the thread has {len(pending)} open questions."
                    )
                request_id = pending[0]["requestId"]
            await self.t3.answer(thread[0], request_id, parsed.answers)
            rec = existing or TaskRecord(
                task_id,
                context_id,
                thread[0],
                None,
                str(folder.root),
                parsed.output_schema,
                "working",
                thread[1],
                0.0,
            )
            rec.state = "working"
            self.state.put_task(rec)
            return rec

        if not parsed.text.strip() and not parsed.files and not parsed.data and not parsed.urls:
            raise InputError("The message has no text, files or data.")

        saved: list[SavedFile] = []
        total = 0
        for filename, data, media_type in parsed.files:
            total += len(data)
            if total > self.cfg.files.max_input_bytes:
                raise InputError(
                    f"The files are larger than {self.cfg.files.max_input_bytes} bytes in total."
                )
            saved.append(folder.save_input(filename, data, media_type))

        prompt = build_prompt(
            parsed,
            folder,
            saved,
            prefix=self.cfg.prompt.prefix,
            template_file=self.cfg.prompt.template_file,
            follow_up=thread is not None,
        )
        output_schema = parsed.output_schema or (existing.output_schema if existing else None)
        message_id = context.message.message_id if context.message else str(uuid.uuid4())
        request_id = f"a2a:{task_id}:{message_id}"[:200]

        if thread is None:
            selection = self._model_selection(parsed.model)
            attachments = await self._attachments(saved)
            first_line = parsed.text.strip().splitlines()[0] if parsed.text.strip() else ""
            title = parsed.title or first_line or "file task"
            result = await self.t3.launch(
                title=(self.cfg.t3.title_prefix + title)[:120],
                message=prompt,
                project_id=self.cfg.t3.project_id,
                model_selection=selection,
                placement_profile=self.cfg.t3.placement_profile,
                runtime_mode=self.cfg.t3.runtime_mode,
                interaction_mode=self.cfg.t3.interaction_mode,
                output_schema=output_schema,
                attachments=attachments,
                client_request_id=request_id,
            )
            thread_id = result["threadId"]
            link = result.get("link")
            self.state.set_context_thread(context_id, thread_id, link)
        else:
            if parsed.model:
                raise InputError("The model is chosen by the first message of a context.")
            thread_id, link = thread
            # A new task in a busy thread waits its turn; a reply to this task's
            # question goes to the running turn.
            mode = "auto" if existing else "queue"
            result = await self.t3.send(
                thread_id=thread_id,
                message=prompt,
                mode=mode,
                output_schema=output_schema,
                client_request_id=request_id,
            )
            link = result.get("link") or link

        rec = TaskRecord(
            task_id=task_id,
            context_id=context_id,
            thread_id=thread_id,
            run_id=result.get("runId"),
            task_dir=str(folder.root),
            output_schema=output_schema,
            state="working",
            link=link,
            updated_at=0.0,
        )
        self.state.put_task(rec)
        return rec

    async def _attachments(self, saved: list[SavedFile]) -> list[dict[str, Any]] | None:
        if not self.cfg.t3.use_attachments or not saved:
            return None
        out = []
        for f in saved[:8]:
            try:
                out.append(
                    await self.t3.upload_attachment(
                        name=f.path.name, mime_type=f.media_type, data=f.path.read_bytes()
                    )
                )
            except McpError as e:
                log.warning("attachment %s not uploaded: %s", f.path.name, e)
        return out or None

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id
        context_id = context.context_id or ""
        assert task_id
        rec = self.state.get_task(task_id)
        if rec is not None:
            try:
                await self.t3.interrupt(
                    rec.thread_id, run_id=rec.run_id, reason="Canceled by the A2A client."
                )
            except McpError as e:
                log.warning("task %s: could not interrupt the T3 run: %s", task_id, e)
            self.state.set_task_state(task_id, "canceled")
        updater = TaskUpdater(event_queue, task_id, context_id)
        await updater.cancel(agent_message(task_id, context_id, "Canceled."))
