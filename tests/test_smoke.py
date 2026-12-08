"""End-to-end smoke test against the real local T3 Code.

Runs only with T3CODE_A2A_SMOKE=1 and a signed-in credential file:

    T3CODE_A2A_SMOKE=1 \
    T3CODE_A2A_SMOKE_CREDENTIALS=~/Library/Application\\ Support/t3code-a2a/t3-credentials.json \
    uv run pytest -s -m smoke

It launches one thread titled `a2a-smoke` in a Scratch folder and asks it to
write `pong` into out/pong.txt. With a Supervised (approval-required) sign-in
the write waits for your approval in T3 Code; the test keeps waiting.
"""

from __future__ import annotations

import base64
import os
import shutil
import time
from pathlib import Path

import pytest

from t3code_a2a.config import ModelsConfig

from .conftest import Bridge, make_config

pytestmark = pytest.mark.smoke

if os.environ.get("T3CODE_A2A_SMOKE") != "1":
    pytest.skip("set T3CODE_A2A_SMOKE=1 to run the smoke test", allow_module_level=True)


async def test_pong_against_real_t3(tmp_path):
    import asyncio

    import httpx

    from t3code_a2a.app import create_app

    creds_src = Path(
        os.path.expanduser(
            os.environ.get(
                "T3CODE_A2A_SMOKE_CREDENTIALS",
                "~/Library/Application Support/t3code-a2a/t3-credentials.json",
            )
        )
    )
    assert creds_src.exists(), f"no credential at {creds_src}; run `t3code-a2a login`"
    cfg = make_config(tmp_path)
    cfg.t3.mcp_url = os.environ.get("T3CODE_A2A_SMOKE_MCP_URL", "http://127.0.0.1:3773/mcp")
    cfg.t3.title_prefix = ""
    cfg.t3.wait_timeout_ms = 30000
    cfg.t3.poll_interval_s = 3
    cfg.models = ModelsConfig()
    if model := os.environ.get("T3CODE_A2A_SMOKE_MODEL"):
        instance, _, name = model.partition(":")
        cfg.models = ModelsConfig(
            allowed={"m": {"instanceId": instance, "model": name}}, default="m"
        )
    cfg.server.state_dir.mkdir(parents=True)
    shutil.copy(creds_src, cfg.credentials_file)
    os.chmod(cfg.credentials_file, 0o600)

    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://a2a.test", timeout=60
        ) as client:
            b = Bridge(cfg, None, client, app)  # type: ignore[arg-type]
            task = await b.send(
                [{"text": "Write the word pong (lowercase, nothing else) into pong.txt."}],
                metadata={"title": "a2a-smoke"},
            )
            print("\nA2A task", task["id"], task["status"]["state"], task.get("metadata"))
            assert task["status"]["state"] == "TASK_STATE_WORKING", task
            deadline = time.monotonic() + float(os.environ.get("T3CODE_A2A_SMOKE_TIMEOUT", 900))
            last = None
            while time.monotonic() < deadline:
                cur = await b.get(task["id"])
                state = cur["status"]["state"]
                if state != last:
                    msg = cur["status"].get("message", {}).get("parts", [{}])[0].get("text", "")
                    print(f"  -> {state}: {msg[:300]}")
                    last = state
                if state in ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED"):
                    break
                await asyncio.sleep(3)
            assert last == "TASK_STATE_COMPLETED", cur
            arts = {a["name"]: a for a in cur["artifacts"]}
            assert "pong.txt" in arts, list(arts)
            part = arts["pong.txt"]["parts"][0]
            assert base64.b64decode(part["raw"]).decode().strip() == "pong"
            assert part["mediaType"] == "text/plain"
            print("artifacts:", list(arts))
