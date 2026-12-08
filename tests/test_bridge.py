from __future__ import annotations

import base64
import uuid

import pytest

from .conftest import TOKEN, b64, running_bridge
from .fake_t3 import FakeT3


async def test_agent_card_is_public_and_rpc_needs_the_token(cfg):
    async with running_bridge(cfg, FakeT3()) as b:
        r = await b.client.get("/.well-known/agent-card.json")
        assert r.status_code == 200
        card = r.json()
        assert card["skills"][0]["id"] == "t3-coding-task"
        assert card["capabilities"].get("streaming") in (False, None)
        assert "bearer" in card["securitySchemes"]
        assert card["supportedInterfaces"][0]["url"] == "http://a2a.test/"

        r = await b.client.post(
            "/", json={"jsonrpc": "2.0", "id": "1", "method": "GetTask", "params": {"id": "x"}}
        )
        assert r.status_code == 401
        r = await b.client.post("/", json={}, headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401
        r = await b.client.get("/healthz")
        assert r.json()["t3Credential"] == "ok"


async def test_task_runs_in_t3_and_returns_files_and_output(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        task = await b.send(
            [
                {"text": "Build the connector."},
                {
                    "raw": b64(b"spec bytes"),
                    "filename": "../spec.pdf",
                    "mediaType": "application/pdf",
                },
                {"data": {"device": "shelly"}},
            ],
            metadata={"outputSchema": schema},
        )
        # Answered at once, while T3 is still working.
        assert task["status"]["state"] == "TASK_STATE_WORKING"
        assert task["metadata"]["t3"]["threadId"] == "thread-1"

        thread = fake.only_thread()
        launch = dict(fake.calls)["t3_thread_launch"]
        assert launch["scratch"] is True
        assert launch["runtimeMode"] == "approval-required"
        assert launch["modelSelection"] == {"instanceId": "claudeAgent", "model": "claude-opus-5-5"}
        assert launch["outputSchema"] == schema
        assert launch["title"] == "A2A: Build the connector."
        msg = launch["message"]
        assert "Build the connector." in msg
        assert '"device": "shelly"' in msg
        in_file = [line for line in msg.splitlines() if "spec.pdf" in line][0]
        path = in_file.split()[1]
        assert path.endswith("/in/spec.pdf")  # no path traversal
        assert open(path, "rb").read() == b"spec bytes"

        fake.complete(
            thread,
            reply="Built it.",
            output={"ok": True},
            files={
                "connector.wasm": b"\0asm\1\0\0\0",
                "docs/README.md": b"# hi",
            },
        )
        done = await b.until(task["id"], "TASK_STATE_COMPLETED")
        arts = {a["name"]: a for a in done["artifacts"]}
        assert arts["response"]["parts"][0]["text"] == "Built it."
        assert arts["output"]["parts"][0]["data"] == {"ok": True}
        wasm = arts["connector.wasm"]["parts"][0]
        assert wasm["mediaType"] == "application/wasm"
        assert base64.b64decode(wasm["raw"]) == b"\0asm\1\0\0\0"
        assert arts["docs/README.md"]["parts"][0]["mediaType"] == "text/markdown"
        assert done["status"]["message"]["parts"][0]["text"].startswith("Built it.")


async def test_follow_up_in_same_context_goes_to_the_same_thread(cfg):
    fake = FakeT3(sse=True)
    async with running_bridge(cfg, fake) as b:
        first = await b.send([{"text": "Write a."}])
        thread = fake.only_thread()
        fake.complete(thread, reply="a done")
        await b.until(first["id"], "TASK_STATE_COMPLETED")

        second = await b.send([{"text": "Now b."}], context_id=first["contextId"])
        assert second["id"] != first["id"]
        assert len(fake.threads) == 1
        send = dict(fake.calls)["t3_thread_send"]
        assert send["threadId"] == thread.thread_id
        assert send["mode"] == "queue"
        assert "Now b." in send["message"]
        fake.complete(thread, reply="b done", files={"b.txt": b"b"})
        done = await b.until(second["id"], "TASK_STATE_COMPLETED")
        names = {a["name"] for a in done["artifacts"]}
        assert names == {"response", "b.txt"}  # only this task's out/


async def test_question_maps_to_input_required_and_reply_continues(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}])
        thread = fake.only_thread()
        thread.pending = [
            {
                "requestId": "q1",
                "questions": [
                    {"id": "color", "question": "Which color?", "options": [{"label": "red"}]}
                ],
            }
        ]
        fake.set_status(thread, "waiting")
        waiting = await b.until(task["id"], "TASK_STATE_INPUT_REQUIRED")
        assert "Which color?" in waiting["status"]["message"]["parts"][0]["text"]

        # Answer the question form exactly.
        again = await b.send(
            [{"data": {"requestId": "q1", "answers": {"color": "red"}}}],
            context_id=task["contextId"],
            task_id=task["id"],
        )
        assert again["status"]["state"] == "TASK_STATE_WORKING"
        assert thread.answers[0]["answers"] == {"color": "red"}
        fake.complete(thread, reply="red it is")
        done = await b.until(task["id"], "TASK_STATE_COMPLETED")
        assert done["artifacts"][0]["parts"][0]["text"] == "red it is"


async def test_approval_while_running_is_input_required(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}])
        thread = fake.only_thread()
        # T3 keeps the run `running` while a permission approval is pending.
        thread.approvals = ["printf pong > out/pong.txt"]
        waiting = await b.until(task["id"], "TASK_STATE_INPUT_REQUIRED")
        text = waiting["status"]["message"]["parts"][0]["text"]
        assert "permission approval" in text and "printf pong" in text
        thread.approvals = []  # approved in T3
        await b.until(task["id"], "TASK_STATE_WORKING")
        fake.complete(thread, reply="ok")
        await b.until(task["id"], "TASK_STATE_COMPLETED")


async def test_approval_wait_and_text_reply(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}])
        thread = fake.only_thread()
        fake.set_status(thread, "waiting")
        waiting = await b.until(task["id"], "TASK_STATE_INPUT_REQUIRED")
        assert "permission approval" in waiting["status"]["message"]["parts"][0]["text"]
        # A text reply steers the same thread.
        await b.send([{"text": "Go ahead."}], context_id=task["contextId"], task_id=task["id"])
        send = dict(fake.calls)["t3_thread_send"]
        assert send["mode"] == "auto"
        fake.complete(thread, reply="ok")
        await b.until(task["id"], "TASK_STATE_COMPLETED")


@pytest.mark.parametrize(
    "status,expected",
    [
        ("failed", "TASK_STATE_FAILED"),
        ("rolled_back", "TASK_STATE_FAILED"),
        ("interrupted", "TASK_STATE_CANCELED"),
    ],
)
async def test_terminal_t3_states(cfg, status, expected):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}])
        fake.set_status(fake.only_thread(), status, reply="it broke")
        done = await b.until(task["id"], expected)
        if expected == "TASK_STATE_FAILED":
            assert "it broke" in done["status"]["message"]["parts"][0]["text"]


async def test_cancel_interrupts_the_t3_run(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}])
        body = await b.rpc("CancelTask", {"id": task["id"]})
        assert body["result"]["status"]["state"] == "TASK_STATE_CANCELED", body
        assert fake.only_thread().interrupted


async def test_missing_t3_credential_fails_with_a_hint(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake, signed_in=False) as b:
        task = await b.send([{"text": "Do it."}])
        assert task["status"]["state"] == "TASK_STATE_FAILED"
        assert "t3code-a2a login" in task["status"]["message"]["parts"][0]["text"]


async def test_model_not_allowed_is_rejected(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Do it."}], metadata={"model": "nope"})
        assert task["status"]["state"] == "TASK_STATE_REJECTED"
        assert not fake.threads
        task = await b.send([{"text": "Do it."}], metadata={"model": "gpt"})
        launch = dict(fake.calls)["t3_thread_launch"]
        assert launch["modelSelection"]["model"] == "gpt-6.2"


async def test_empty_message_is_rejected(cfg):
    async with running_bridge(cfg, FakeT3()) as b:
        task = await b.send([{"text": "   "}])
        assert task["status"]["state"] == "TASK_STATE_REJECTED"


async def test_running_task_survives_a_restart(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        task = await b.send([{"text": "Long job."}])
    # The bridge restarts while T3 keeps working.
    fake.complete(
        fake.only_thread(), reply="finished while you were away", files={"r.bin": b"\1\2"}
    )
    async with running_bridge(cfg, fake) as b:
        done = await b.until(task["id"], "TASK_STATE_COMPLETED")
        names = {a["name"] for a in done["artifacts"]}
        assert names == {"response", "r.bin"}


async def test_rest_binding_works(cfg):
    fake = FakeT3()
    async with running_bridge(cfg, fake) as b:
        r = await b.client.post(
            "/message:send",
            json={
                "message": {
                    "messageId": str(uuid.uuid4()),
                    "role": "ROLE_USER",
                    "parts": [{"text": "hello"}],
                }
            },
            headers={"Authorization": f"Bearer {TOKEN}", "A2A-Version": "1.0"},
        )
        assert r.status_code == 200, r.text
        task = r.json()["task"]
        assert task["status"]["state"] == "TASK_STATE_WORKING"
        r = await b.client.get(
            f"/tasks/{task['id']}",
            headers={"Authorization": f"Bearer {TOKEN}", "A2A-Version": "1.0"},
        )
        assert r.status_code == 200
