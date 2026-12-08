from __future__ import annotations

import asyncio
import base64
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from t3code_a2a.app import create_app
from t3code_a2a.config import Config, ModelsConfig
from t3code_a2a.mcp_client import McpClient
from t3code_a2a.oauth import Credentials, save_credentials

from .fake_t3 import ORIGIN, FakeT3

TOKEN = "test-bearer-token-0123456789"


def make_config(tmp_path: Path) -> Config:
    cfg = Config()
    cfg.server.state_dir = tmp_path / "state"
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    cfg.server.auth_token_file = token_file
    cfg.server.public_url = "http://a2a.test"
    cfg.t3.mcp_url = f"{ORIGIN}/mcp"
    cfg.t3.poll_interval_s = 0.05
    cfg.t3.wait_timeout_ms = 1000
    cfg.models = ModelsConfig(
        allowed={
            "opus": {"instanceId": "claudeAgent", "model": "claude-opus-5-5"},
            "gpt": {"instanceId": "codex", "model": "gpt-6.2"},
        },
        default="opus",
    )
    return cfg


class Bridge:
    def __init__(self, cfg: Config, fake: FakeT3, client: httpx.AsyncClient, app) -> None:
        self.cfg = cfg
        self.fake = fake
        self.client = client
        self.app = app

    async def rpc(self, method: str, params: dict, *, auth: bool = True) -> dict:
        headers = {"A2A-Version": "1.0"}
        if auth:
            headers["Authorization"] = f"Bearer {TOKEN}"
        r = await self.client.post(
            "/",
            json={"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params},
            headers=headers,
        )
        r.raise_for_status()
        return r.json()

    async def send(
        self,
        parts: list[dict],
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict | None = None,
    ) -> dict:
        message: dict = {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": parts}
        if context_id:
            message["contextId"] = context_id
        if task_id:
            message["taskId"] = task_id
        if metadata:
            message["metadata"] = metadata
        body = await self.rpc("SendMessage", {"message": message})
        assert "result" in body, body
        return body["result"]["task"]

    async def get(self, task_id: str) -> dict:
        body = await self.rpc("GetTask", {"id": task_id})
        assert "result" in body, body
        return body["result"]

    async def until(self, task_id: str, *states: str, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            task = await self.get(task_id)
            if task["status"]["state"] in states:
                return task
            if time.monotonic() > deadline:
                raise AssertionError(f"task stayed {task['status']['state']}: {task}")
            await asyncio.sleep(0.05)


@asynccontextmanager
async def running_bridge(cfg: Config, fake: FakeT3, *, signed_in: bool = True):
    if signed_in:
        now = time.time()
        save_credentials(
            cfg.credentials_file,
            Credentials(
                mcp_url=cfg.t3.mcp_url,
                resource=cfg.t3.mcp_url,
                issuer=ORIGIN,
                client_id="c",
                access_token=fake.issue_token(),
                scope="orchestration:read orchestration:operate",
                access="approval-required",
                expires_at=now + 86400,
                obtained_at=now,
            ),
        )
    from t3code_a2a.oauth import CredentialSource

    creds = CredentialSource(cfg.credentials_file)
    mcp_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app), base_url=ORIGIN)
    mcp = McpClient(cfg.t3.mcp_url, creds.token, http=mcp_http)
    app = create_app(cfg, mcp=mcp)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://a2a.test"
        ) as client:
            yield Bridge(cfg, fake, client, app)
    await mcp_http.aclose()


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return make_config(tmp_path)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()
