"""Sign in to T3 Code's outside-agents MCP server and keep the credential.

T3 Code's MCP OAuth (apps/server/src/auth/McpOAuth.ts upstream):
- dynamic client registration, public client, PKCE S256, no client secret;
- the sign-in is approved with a one-time pairing code (Settings -> Sharing &
  access, or `t3 auth pairing create`) or by an already signed-in browser;
- only the authorization_code grant: there are no refresh tokens. A session
  lasts 30 days and is then renewed by signing in again.

`login_with_pairing_code` completes the whole flow without a browser by
posting the pairing-code decision the sign-in page would post.
`login_with_browser` opens the sign-in page and catches the redirect on a
loopback port instead.
`login_auto` is for the machine T3 runs on: it mints the pairing code itself
with the owner's `t3` CLI (a five-minute session that may create pairing
codes, revoked right after), the way the fleet's prism-host does, so a service
can sign in and renew without anyone at the keyboard.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

CLIENT_NAME = "t3code-a2a"
REDIRECT_PATH = "/t3code-a2a/callback"
# Loopback redirects match regardless of port (RFC 8252 section 7.3).
REDIRECT_URI = f"http://127.0.0.1{REDIRECT_PATH}"


class LoginError(Exception):
    pass


@dataclass
class Credentials:
    mcp_url: str
    resource: str
    issuer: str
    client_id: str
    access_token: str
    scope: str
    access: str
    expires_at: float
    obtained_at: float

    def expires_in(self) -> float:
        return self.expires_at - time.time()

    def expired(self) -> bool:
        return self.expires_in() <= 0


def save_credentials(path: Path, creds: Credentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=".t3-credentials.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(asdict(creds), fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def load_credentials(path: Path) -> Credentials | None:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    return Credentials(**data)


class CredentialSource:
    """Hands the current access token to the MCP client; re-reads the file when it changes,
    so a `t3code-a2a login` takes effect without restarting the server."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: float | None = None
        self._creds: Credentials | None = None

    def current(self) -> Credentials | None:
        try:
            mtime = self.path.stat().st_mtime
        except FileNotFoundError:
            self._creds, self._mtime = None, None
            return None
        if mtime != self._mtime:
            self._creds = load_credentials(self.path)
            self._mtime = mtime
        return self._creds

    def token(self) -> str | None:
        creds = self.current()
        return creds.access_token if creds else None


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


@dataclass
class _Server:
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _discover(http: httpx.Client, mcp_url: str) -> _Server:
    origin = _origin(mcp_url)
    path = urlsplit(mcp_url).path or "/"
    prm = None
    for candidate in (
        f"{origin}/.well-known/oauth-protected-resource{path}",
        f"{origin}/.well-known/oauth-protected-resource",
    ):
        r = http.get(candidate)
        if r.status_code == 200:
            prm = r.json()
            break
    if prm is None:
        raise LoginError(f"{origin} does not publish OAuth protected-resource metadata")
    issuer = (prm.get("authorization_servers") or [origin])[0]
    r = http.get(f"{issuer.rstrip('/')}/.well-known/oauth-authorization-server")
    if r.status_code != 200:
        raise LoginError(f"no OAuth authorization-server metadata at {issuer}")
    asm = r.json()
    return _Server(
        resource=prm.get("resource", mcp_url),
        issuer=asm.get("issuer", issuer),
        authorization_endpoint=asm["authorization_endpoint"],
        token_endpoint=asm["token_endpoint"],
        registration_endpoint=asm["registration_endpoint"],
    )


def _register(http: httpx.Client, server: _Server) -> str:
    r = http.post(
        server.registration_endpoint,
        json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "none",
        },
    )
    if r.status_code not in (200, 201):
        raise LoginError(f"client registration failed: HTTP {r.status_code}: {r.text[:300]}")
    return r.json()["client_id"]


def _exchange(
    http: httpx.Client,
    server: _Server,
    *,
    mcp_url: str,
    client_id: str,
    code: str,
    redirect_uri: str,
    verifier: str,
    access: str,
) -> Credentials:
    r = http.post(
        server.token_endpoint,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": server.resource,
        },
    )
    if r.status_code != 200:
        raise LoginError(f"token exchange failed: HTTP {r.status_code}: {r.text[:300]}")
    tok = r.json()
    now = time.time()
    return Credentials(
        mcp_url=mcp_url,
        resource=server.resource,
        issuer=server.issuer,
        client_id=client_id,
        access_token=tok["access_token"],
        scope=tok.get("scope", ""),
        access=access,
        expires_at=now + float(tok.get("expires_in", 30 * 86400)),
        obtained_at=now,
    )


def _code_from_redirect(redirect_to: str, state: str) -> str:
    query = parse_qs(urlsplit(redirect_to).query)
    if "error" in query:
        desc = query.get("error_description", [""])[0]
        raise LoginError(f"sign-in refused: {query['error'][0]} {desc}".strip())
    if query.get("state", [None])[0] != state:
        raise LoginError("sign-in redirect carried the wrong state")
    code = query.get("code", [None])[0]
    if not code:
        raise LoginError("sign-in redirect carried no code")
    return code


def login_with_pairing_code(
    mcp_url: str,
    pairing_code: str,
    *,
    access: str = "approval-required",
    timeout: float = 30,
    http: httpx.Client | None = None,
) -> Credentials:
    with contextlib.ExitStack() as stack:
        if http is None:
            http = stack.enter_context(httpx.Client(timeout=timeout, follow_redirects=False))
        server = _discover(http, mcp_url)
        client_id = _register(http, server)
        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(24)
        authorization = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": server.resource,
        }
        r = http.post(
            f"{server.issuer.rstrip('/')}/oauth/mcp/decision",
            json={
                "authorization": authorization,
                "decision": {"_tag": "pairing-code", "access": access, "code": pairing_code},
            },
        )
        if r.status_code != 200:
            try:
                message = r.json().get("message") or r.text
            except ValueError:
                message = r.text
            raise LoginError(f"T3 did not accept the pairing code: {message[:300]}")
        code = _code_from_redirect(r.json()["redirectTo"], state)
        return _exchange(
            http,
            server,
            mcp_url=mcp_url,
            client_id=client_id,
            code=code,
            redirect_uri=REDIRECT_URI,
            verifier=verifier,
            access=access,
        )


def login_with_browser(
    mcp_url: str, *, access: str = "approval-required", timeout: float = 600, open_browser=None
) -> Credentials:
    """Open T3's sign-in page; the owner approves it (pairing code or signed-in browser)."""
    result: dict[str, Any] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if urlsplit(self.path).path != REDIRECT_PATH:
                self.send_response(404)
                self.end_headers()
                return
            result["url"] = self.path
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"t3code-a2a is signed in. You can close this tab.\n")

        def log_message(self, *args):  # silence
            pass

    with httpx.Client(timeout=30, follow_redirects=False) as http:
        server = _discover(http, mcp_url)
        client_id = _register(http, server)
        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(24)
        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        httpd.timeout = 1
        redirect_uri = f"http://127.0.0.1:{httpd.server_port}{REDIRECT_PATH}"
        url = (
            server.authorization_endpoint
            + "?"
            + urlencode(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                    "resource": server.resource,
                }
            )
        )
        print(f"Open this URL to approve t3code-a2a in T3 Code (choose access: {access}):\n{url}")
        if open_browser:
            open_browser(url)
        deadline = time.time() + timeout
        try:
            while "url" not in result and time.time() < deadline:
                httpd.handle_request()
        finally:
            httpd.server_close()
        if "url" not in result:
            raise LoginError("timed out waiting for the sign-in redirect")
        code = _code_from_redirect(result["url"], state)
        return _exchange(
            http,
            server,
            mcp_url=mcp_url,
            client_id=client_id,
            code=code,
            redirect_uri=redirect_uri,
            verifier=verifier,
            access=access,
        )


def revoke(creds: Credentials, timeout: float = 15) -> bool:
    with httpx.Client(timeout=timeout) as http:
        r = http.post(
            f"{creds.issuer.rstrip('/')}/oauth/mcp/revoke",
            data={"token": creds.access_token, "token_type_hint": "access_token"},
        )
        return r.status_code == 200


def _scopes_for(access: str) -> list[str]:
    """Scopes a session for `access` holds; a pairing code grants only what its maker holds."""
    if access == "read-only":
        return ["orchestration:read"]
    if access == "full-access":
        return [
            "orchestration:read",
            "orchestration:operate",
            "settings:write",
            "source-control:write",
        ]
    return ["orchestration:read", "orchestration:operate"]


def find_t3_cli(explicit: str | None = None) -> str:
    for candidate in (
        explicit,
        os.environ.get("T3CODE_A2A_T3_CLI"),
        str(Path.home() / ".t3" / "bin" / "t3"),
        shutil.which("t3"),
    ):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    raise LoginError("no `t3` CLI found (pass --t3 or set T3CODE_A2A_T3_CLI)")


def _t3(cli: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [cli, *args, "--log-level", "none"], capture_output=True, text=True, timeout=60
    )


def login_auto(
    mcp_url: str,
    *,
    t3_cli: str,
    access: str = "approval-required",
    label: str = CLIENT_NAME,
    http: httpx.Client | None = None,
) -> Credentials:
    """Sign in on T3's own machine: mint a pairing code with the owner's t3 CLI and use it."""
    cmd = ["auth", "session", "issue", "--scope", "access:write"]
    for scope in _scopes_for(access):
        cmd += ["--scope", scope]
    cmd += ["--ttl", "5m", "--label", f"{label}: pairing", "--json"]
    done = _t3(t3_cli, *cmd)
    if done.returncode != 0:
        raise LoginError(f"`t3 auth session issue` failed: {done.stderr.strip()[-300:]}")
    try:
        admin = json.loads(done.stdout)
        admin_token = admin["token"]
    except (ValueError, KeyError):
        raise LoginError("`t3 auth session issue` printed no token") from None
    origin = _origin(mcp_url)
    try:
        with contextlib.ExitStack() as stack:
            if http is None:
                http = stack.enter_context(httpx.Client(timeout=30, follow_redirects=False))
            r = http.post(
                f"{origin}/api/auth/pairing-token",
                json={"access": access, "label": label},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            if r.status_code != 200:
                raise LoginError(f"T3 issued no pairing code: HTTP {r.status_code}: {r.text[:300]}")
            code = r.json().get("credential")
            if not code:
                raise LoginError("T3 issued no pairing code")
            return login_with_pairing_code(mcp_url, code, access=access, http=http)
    finally:
        if session_id := admin.get("sessionId"):
            _t3(t3_cli, "auth", "session", "revoke", session_id)
