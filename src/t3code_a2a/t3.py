"""Typed-ish wrappers over T3 Code's outside-agents MCP tools."""

from __future__ import annotations

from typing import Any

import httpx

from .mcp_client import McpClient, McpError

RUNNING = frozenset({"preparing", "queued", "starting", "running"})
WAITING = "waiting"
COMPLETED = "completed"
FAILED = frozenset({"failed", "rolled_back"})
STOPPED = frozenset({"interrupted", "cancelled"})


class T3:
    def __init__(self, mcp: McpClient, *, http: httpx.AsyncClient | None = None) -> None:
        self.mcp = mcp
        self._http = http

    async def launch(
        self,
        *,
        title: str,
        message: str,
        project_id: str | None,
        model_selection: dict[str, Any] | None,
        placement_profile: str | None,
        runtime_mode: str | None,
        interaction_mode: str | None,
        output_schema: dict[str, Any] | None,
        attachments: list[dict[str, Any]] | None,
        client_request_id: str,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "title": title,
            "message": message,
            "clientRequestId": client_request_id,
        }
        if project_id:
            args["projectId"] = project_id
        else:
            args["scratch"] = True
        if model_selection:
            args["modelSelection"] = model_selection
        elif placement_profile:
            args["placementProfile"] = placement_profile
        if runtime_mode:
            args["runtimeMode"] = runtime_mode
        if interaction_mode:
            args["interactionMode"] = interaction_mode
        if output_schema:
            args["outputSchema"] = output_schema
        if attachments:
            args["attachments"] = attachments
        return await self.mcp.call_tool("t3_thread_launch", args)

    async def send(
        self,
        *,
        thread_id: str,
        message: str,
        mode: str,
        output_schema: dict[str, Any] | None,
        client_request_id: str,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "threadId": thread_id,
            "message": message,
            "mode": mode,
            "clientRequestId": client_request_id,
        }
        if output_schema:
            args["outputSchema"] = output_schema
        return await self.mcp.call_tool("t3_thread_send", args)

    async def send_attachments(
        self, *, thread_id: str, attachments: list[dict[str, Any]], message: str | None
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"threadId": thread_id, "attachments": attachments}
        if message:
            args["message"] = message
        return await self.mcp.call_tool("t3_thread_send_attachments", args)

    async def wait(
        self,
        *,
        thread_id: str,
        run_id: str | None,
        timeout_ms: int,
        until_output: bool = False,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"threadId": thread_id, "timeoutMs": timeout_ms}
        if run_id:
            args["runId"] = run_id
        if until_output:
            args["untilOutput"] = True
        # The call itself may take up to timeout_ms; leave headroom.
        return await self.mcp.call_tool("t3_thread_wait", args, timeout=timeout_ms / 1000 + 30)

    async def read(self, thread_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self.mcp.call_tool("t3_thread_read", {"threadId": thread_id, **kwargs})

    async def pending_requests(self, thread_id: str) -> list[dict[str, Any]]:
        """The thread's open questions (with their text). Permission approvals are not listed."""
        listed = await self.mcp.call_tool(
            "t3_pending_request", {"action": "list", "threadId": thread_id}
        )
        out = []
        for request_id in (listed or {}).get("requestIds", []):
            try:
                out.append(
                    await self.mcp.call_tool(
                        "t3_pending_request",
                        {"action": "read", "threadId": thread_id, "requestId": request_id},
                    )
                )
            except McpError:
                out.append({"requestId": request_id, "questions": []})
        return out

    async def answer(self, thread_id: str, request_id: str, answers: dict[str, Any]) -> Any:
        return await self.mcp.call_tool(
            "t3_pending_request",
            {
                "action": "respond",
                "threadId": thread_id,
                "requestId": request_id,
                "answers": answers,
            },
        )

    async def interrupt(self, thread_id: str, *, run_id: str | None, reason: str) -> Any:
        args: dict[str, Any] = {"threadId": thread_id, "reason": reason}
        if run_id:
            args["runId"] = run_id
        return await self.mcp.call_tool("t3_thread_interrupt", args)

    async def upload_attachment(self, *, name: str, mime_type: str, data: bytes) -> dict[str, Any]:
        """Upload one file through t3_attachment_prepare_upload; returns a launch attachment."""
        kind = "image" if mime_type.startswith("image/") else "file"
        prepared = await self.mcp.call_tool(
            "t3_attachment_prepare_upload",
            {"upload": {"type": kind, "name": name, "mimeType": mime_type, "sizeBytes": len(data)}},
        )
        headers = {"Content-Type": mime_type}
        url = prepared.get("uploadUrl")
        if not url and prepared.get("relativeUrl"):
            origin = self.mcp.url.split("/mcp", 1)[0]
            url = origin + prepared["relativeUrl"]
            # Our own server: the relative URL takes the MCP credential.
            if token := self.mcp._token():
                headers["Authorization"] = f"Bearer {token}"
        if not url:
            raise McpError("t3_attachment_prepare_upload returned no upload URL")
        http = self._http or httpx.AsyncClient(timeout=120)
        try:
            r = await http.post(url, content=data, headers=headers)
            if r.status_code >= 400:
                raise McpError(f"attachment upload failed: HTTP {r.status_code}")
        finally:
            if self._http is None:
                await http.aclose()
        return {
            "type": kind,
            "id": prepared.get("attachmentId") or prepared.get("id"),
            "name": name,
            "mimeType": mime_type,
            "sizeBytes": len(data),
        }


def final_reply(read_result: dict[str, Any], run_id: str | None) -> tuple[str, dict | None]:
    """The run's last assistant message from a t3_thread_read (messages view).

    Returns (text, item) where item can be used to fetch the rest of truncated text."""
    items = [
        i
        for i in read_result.get("items", [])
        if i.get("type") == "assistant_message" and (run_id is None or i.get("runId") == run_id)
    ]
    if not items:
        return "", None
    last = max(items, key=lambda i: i.get("position", 0))
    return last.get("text") or "", last
