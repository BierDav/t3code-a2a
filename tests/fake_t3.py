"""A fake T3 Code outside-agents server: MCP (Streamable HTTP) plus its OAuth endpoints.

Threads are scripted by the test: launch/send create a run in `running`, and
the test moves it on with complete()/fail()/wait_for_input()."""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import re
import secrets
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

ORIGIN = "http://t3.test"
PAIRING_CODE = "SUPERVISED-ABCDEFGH2345"


@dataclass
class Run:
    run_id: str
    message: str
    status: str = "running"
    output_schema: dict | None = None
    output: Any = None
    reply: str = ""


@dataclass
class Thread:
    thread_id: str
    title: str
    args: dict
    runs: list[Run] = field(default_factory=list)
    pending: list[dict] = field(default_factory=list)
    interrupted: list[str] = field(default_factory=list)
    approvals: list[str] = field(default_factory=list)
    answers: list[dict] = field(default_factory=list)


class FakeT3:
    def __init__(self, *, sse: bool = False) -> None:
        self.sse = sse
        self.tokens: set[str] = set()
        self.codes: dict[str, dict] = {}
        self.threads: dict[str, Thread] = {}
        self.calls: list[tuple[str, dict]] = []
        self.sessions: set[str] = set()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.client_request_ids: dict[str, str] = {}
        self.pairing_requests: list[dict] = []
        self.app = Starlette(
            routes=[
                Route("/mcp", self.mcp, methods=["POST"]),
                Route("/.well-known/oauth-protected-resource/mcp", self.prm, methods=["GET"]),
                Route("/.well-known/oauth-authorization-server", self.asm, methods=["GET"]),
                Route("/oauth/mcp/register", self.register, methods=["POST"]),
                Route("/oauth/mcp/decision", self.decision, methods=["POST"]),
                Route("/oauth/mcp/token", self.token, methods=["POST"]),
                Route("/api/auth/pairing-token", self.pairing_token, methods=["POST"]),
            ]
        )

    # ---- test controls -------------------------------------------------
    def issue_token(self) -> str:
        tok = secrets.token_urlsafe(16)
        self.tokens.add(tok)
        return tok

    def only_thread(self) -> Thread:
        assert len(self.threads) == 1, self.threads
        return next(iter(self.threads.values()))

    def latest_run(self, thread: Thread) -> Run:
        return thread.runs[-1]

    @staticmethod
    def output_dir(run: Run) -> Path:
        m = re.search(r"into (\S+/out)\b", run.message)
        assert m, run.message
        return Path(m.group(1))

    def complete(
        self,
        thread: Thread,
        reply: str = "Done.",
        files: dict[str, bytes] | None = None,
        output: Any = None,
    ) -> None:
        run = self.latest_run(thread)
        out = self.output_dir(run)
        for name, data in (files or {}).items():
            (out / name).parent.mkdir(parents=True, exist_ok=True)
            (out / name).write_bytes(data)
        run.reply = reply
        run.output = output
        run.status = "completed"

    def set_status(self, thread: Thread, status: str, reply: str = "") -> None:
        run = self.latest_run(thread)
        run.status = status
        run.reply = reply

    ADMIN_TOKEN = "admin-session-token"

    async def pairing_token(self, request: Request) -> Response:
        if request.headers.get("authorization") != f"Bearer {self.ADMIN_TOKEN}":
            return JSONResponse({"message": "unauthorized"}, status_code=401)
        body = await request.json()
        self.pairing_requests.append(body)
        return JSONResponse({"credential": PAIRING_CODE, "id": "p1"})

    # ---- OAuth ------------------------------------------------------------
    async def prm(self, request: Request) -> Response:
        return JSONResponse({"resource": f"{ORIGIN}/mcp", "authorization_servers": [ORIGIN]})

    async def asm(self, request: Request) -> Response:
        return JSONResponse(
            {
                "issuer": ORIGIN,
                "authorization_endpoint": f"{ORIGIN}/oauth/mcp/authorize",
                "token_endpoint": f"{ORIGIN}/oauth/mcp/token",
                "registration_endpoint": f"{ORIGIN}/oauth/mcp/register",
                "revocation_endpoint": f"{ORIGIN}/oauth/mcp/revoke",
            }
        )

    async def register(self, request: Request) -> Response:
        body = await request.json()
        client_id = (
            "client-"
            + base64.urlsafe_b64encode(json.dumps(body["redirect_uris"]).encode()).decode()
        )
        return JSONResponse(
            {
                "client_id": client_id,
                "client_name": body.get("client_name"),
                "redirect_uris": body["redirect_uris"],
            },
            status_code=201,
        )

    async def decision(self, request: Request) -> Response:
        body = await request.json()
        auth, dec = body["authorization"], body["decision"]
        if dec.get("_tag") != "pairing-code" or dec.get("code") != PAIRING_CODE:
            return JSONResponse(
                {"_tag": "AuthMcpApprovalError", "message": "Unknown or used code."},
                status_code=400,
            )
        code = secrets.token_urlsafe(16)
        self.codes[code] = {**auth, "access": dec["access"]}
        q = urlencode({"code": code, "state": auth["state"], "iss": ORIGIN})
        return JSONResponse({"redirectTo": f"{auth['redirect_uri']}?{q}"})

    async def token(self, request: Request) -> Response:
        form = parse_qs((await request.body()).decode())
        f = {k: v[0] for k, v in form.items()}
        pending = self.codes.pop(f.get("code", ""), None)
        if pending is None:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        digest = hashlib.sha256(f["code_verifier"].encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if challenge != pending["code_challenge"] or f["redirect_uri"] != pending["redirect_uri"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        tok = self.issue_token()
        return JSONResponse(
            {
                "access_token": tok,
                "token_type": "Bearer",
                "expires_in": 30 * 86400,
                "scope": "orchestration:read orchestration:operate",
            }
        )

    # ---- MCP ----------------------------------------------------------------
    async def mcp(self, request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.tokens:
            return JSONResponse({"error": "invalid_mcp_credential"}, status_code=401)
        msg = await request.json()
        method = msg.get("method")
        if "id" not in msg:
            return Response(status_code=202)
        if method == "initialize":
            sid = secrets.token_hex(8)
            self.sessions.add(sid)
            return self._reply(
                msg,
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake-t3", "version": "0"},
                },
                headers={"mcp-session-id": sid},
            )
        if request.headers.get("mcp-session-id") not in self.sessions:
            return Response(status_code=404)
        if method == "tools/call":
            name = msg["params"]["name"]
            args = msg["params"].get("arguments", {})
            self.calls.append((name, args))
            try:
                fn = getattr(self, "tool_" + name, None)
                if fn is None:
                    raise ToolError(f"unknown tool {name}")
                result = fn(args)
            except ToolError as e:
                return self._reply(
                    msg, {"content": [{"type": "text", "text": str(e)}], "isError": True}
                )
            return self._reply(
                msg,
                {
                    "content": [{"type": "text", "text": json.dumps(result)}],
                    "structuredContent": result,
                },
            )
        return self._reply(msg, None, error={"code": -32601, "message": "no such method"})

    def _reply(self, msg, result, *, error=None, headers=None) -> Response:
        body = {"jsonrpc": "2.0", "id": msg["id"]}
        if error:
            body["error"] = error
        else:
            body["result"] = result
        if self.sse:
            text = f"event: message\ndata: {json.dumps(body)}\n\n"
            return Response(text, media_type="text/event-stream", headers=headers)
        return JSONResponse(body, headers=headers)

    # ---- tools ----------------------------------------------------------------
    def _new_run(self, thread: Thread, message: str, schema: dict | None) -> Run:
        run = Run(
            run_id=f"run:{thread.thread_id}:{len(thread.runs) + 1}",
            message=message,
            output_schema=schema,
        )
        thread.runs.append(run)
        return run

    def tool_t3_thread_launch(self, args: dict) -> dict:
        assert "projectId" in args or args.get("scratch") is True
        crid = args.get("clientRequestId")
        if crid in self.client_request_ids:
            thread = self.threads[self.client_request_ids[crid]]
        else:
            tid = f"thread-{next(self._ids)}"
            thread = Thread(tid, args["title"], args)
            self.threads[tid] = thread
            self._new_run(thread, args["message"], args.get("outputSchema"))
            if crid:
                self.client_request_ids[crid] = tid
        run = thread.runs[-1]
        return {
            "threadId": thread.thread_id,
            "link": f"[{thread.title}](t3-thread://x/{thread.thread_id})",
            "runId": run.run_id,
            "status": run.status,
        }

    def tool_t3_thread_send(self, args: dict) -> dict:
        thread = self.threads[args["threadId"]]
        run = self._new_run(thread, args["message"], args.get("outputSchema"))
        return {
            "threadId": thread.thread_id,
            "messageId": "m",
            "runId": run.run_id,
            "status": run.status,
            "delivery": "started",
        }

    def tool_t3_thread_wait(self, args: dict) -> dict:
        thread = self.threads[args["threadId"]]
        run = (
            next(r for r in thread.runs if r.run_id == args.get("runId"))
            if args.get("runId")
            else thread.runs[-1]
        )
        res = {
            "threadId": thread.thread_id,
            "runId": run.run_id,
            "status": run.status,
            "timedOut": run.status in ("running", "waiting"),
        }
        if run.output is not None:
            res["output"] = run.output
        return res

    def tool_t3_thread_read(self, args: dict) -> dict:
        thread = self.threads[args["threadId"]]
        summary = {
            "threadId": thread.thread_id,
            "pendingRequestCount": len(thread.pending) + len(thread.approvals),
        }
        if args.get("view") == "activity":
            items = [
                {"position": 100 + n, "type": "approval_request", "status": "waiting", "text": text}
                for n, text in enumerate(thread.approvals)
            ]
            return {"thread": summary, "items": items}
        items = []
        for pos, run in enumerate(thread.runs):
            if run.reply:
                items.append(
                    {
                        "position": pos * 10,
                        "itemId": f"i{pos}",
                        "runId": run.run_id,
                        "type": "assistant_message",
                        "text": "thinking...",
                        "textTruncated": False,
                    }
                )
                items.append(
                    {
                        "position": pos * 10 + 1,
                        "itemId": f"j{pos}",
                        "runId": run.run_id,
                        "type": "assistant_message",
                        "text": run.reply,
                        "textTruncated": False,
                    }
                )
        return {"thread": summary, "items": items}

    def tool_t3_pending_request(self, args: dict) -> dict:
        thread = self.threads[args["threadId"]]
        if args["action"] == "list":
            return {"requestIds": [p["requestId"] for p in thread.pending]}
        if args["action"] == "read":
            return next(p for p in thread.pending if p["requestId"] == args["requestId"])
        thread.answers.append(args)
        thread.pending = [p for p in thread.pending if p["requestId"] != args["requestId"]]
        thread.runs[-1].status = "running"
        return {"sequence": 1}

    def tool_t3_thread_interrupt(self, args: dict) -> dict:
        thread = self.threads[args["threadId"]]
        thread.interrupted.append(args.get("runId"))
        for run in thread.runs:
            if run.status in ("running", "waiting"):
                run.status = "interrupted"
        return {"threadId": thread.thread_id}


class ToolError(Exception):
    pass
