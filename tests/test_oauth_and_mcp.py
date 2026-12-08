from __future__ import annotations

import stat

import httpx
import pytest
from starlette.testclient import TestClient

from t3code_a2a.mcp_client import McpAuthError, McpClient, McpToolError, _parse_sse
from t3code_a2a.oauth import (
    CredentialSource,
    LoginError,
    load_credentials,
    login_auto,
    login_with_pairing_code,
    save_credentials,
)

from .fake_t3 import ORIGIN, PAIRING_CODE, FakeT3


def test_pairing_code_login_issues_a_working_token(tmp_path):
    fake = FakeT3()
    with TestClient(fake.app, base_url=ORIGIN, follow_redirects=False) as http:
        creds = login_with_pairing_code(f"{ORIGIN}/mcp", PAIRING_CODE, http=http)
    assert creds.access_token in fake.tokens
    assert creds.access == "approval-required"
    assert 29 * 86400 < creds.expires_in() <= 30 * 86400

    path = tmp_path / "sub" / "creds.json"
    save_credentials(path, creds)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_credentials(path) == creds
    assert CredentialSource(path).token() == creds.access_token


def test_wrong_pairing_code_is_refused():
    fake = FakeT3()
    with TestClient(fake.app, base_url=ORIGIN, follow_redirects=False) as http:
        with pytest.raises(LoginError, match="Unknown or used code"):
            login_with_pairing_code(f"{ORIGIN}/mcp", "WRONG", http=http)


@pytest.mark.parametrize("sse", [False, True])
async def test_mcp_client_calls_tools(sse):
    fake = FakeT3(sse=sse)
    token = fake.issue_token()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app), base_url=ORIGIN)
    client = McpClient(f"{ORIGIN}/mcp", lambda: token, http=http)
    res = await client.call_tool(
        "t3_thread_launch", {"title": "t", "message": "m", "scratch": True}
    )
    assert res["threadId"] == "thread-1"
    # The server forgets the session: the client initializes again by itself.
    fake.sessions.clear()
    res = await client.call_tool("t3_thread_wait", {"threadId": "thread-1"})
    assert res["status"] == "running"
    with pytest.raises(McpToolError):
        await client.call_tool("no_such_tool_x", {})
    await http.aclose()


async def test_mcp_client_reports_auth_errors():
    fake = FakeT3()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake.app), base_url=ORIGIN)
    client = McpClient(f"{ORIGIN}/mcp", lambda: "bad", http=http)
    with pytest.raises(McpAuthError):
        await client.call_tool("t3_thread_list", {})
    await http.aclose()


def test_sse_parser_handles_multiline_and_noise():
    body = 'event: message\ndata: {"a":\ndata: 1}\n\n: comment\n\ndata: not json\n\n'
    assert _parse_sse(body) == [{"a": 1}]


def test_auto_login_mints_the_code_with_the_t3_cli(tmp_path):
    fake = FakeT3()
    log = tmp_path / "calls"
    cli = tmp_path / "t3"
    issued = f'{{"sessionId":"s1","token":"{FakeT3.ADMIN_TOKEN}"}}'
    cli.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {log}\n'
        'case "$*" in\n'
        f"  \"auth session issue\"*) echo '{issued}' ;;\n"
        "esac\n"
    )
    cli.chmod(0o755)
    with TestClient(fake.app, base_url=ORIGIN, follow_redirects=False) as http:
        creds = login_auto(f"{ORIGIN}/mcp", t3_cli=str(cli), http=http)
    assert creds.access_token in fake.tokens
    assert fake.pairing_requests == [{"access": "approval-required", "label": "t3code-a2a"}]
    calls = log.read_text().splitlines()
    assert calls[0].startswith("auth session issue --scope access:write")
    assert "--scope orchestration:operate" in calls[0] and "--ttl 5m" in calls[0]
    assert calls[1].startswith("auth session revoke s1")
