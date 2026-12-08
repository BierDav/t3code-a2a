"""A small MCP client for the Streamable HTTP transport: initialize and tools/call.

T3 Code's outside-agents server needs nothing else from us. Keeping this to
plain httpx avoids depending on a fast-moving MCP SDK for two methods.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"


class McpError(Exception):
    """Transport or protocol failure."""


class McpAuthError(McpError):
    """The server rejected our credential (missing, expired or revoked)."""


class McpToolError(McpError):
    """The tool ran and reported an error (isError: true or a JSON-RPC error)."""


def _parse_sse(body: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    data: list[str] = []
    for line in body.splitlines() + [""]:
        if line == "":
            if data:
                try:
                    messages.append(json.loads("\n".join(data)))
                except json.JSONDecodeError:
                    log.debug("ignoring non-JSON SSE event")
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    return messages


def tool_result_payload(result: dict[str, Any]) -> Any:
    """The useful value of a CallToolResult: structuredContent, else JSON text, else text."""
    if result.get("isError"):
        texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        raise McpToolError("; ".join(t for t in texts if t) or "tool reported an error")
    if "structuredContent" in result and result["structuredContent"] is not None:
        return result["structuredContent"]
    texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    text = "\n".join(texts)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


class McpClient:
    def __init__(
        self,
        url: str,
        token: Callable[[], str | None],
        *,
        client_name: str = "t3code-a2a",
        client_version: str = "0.1.0",
        http: httpx.AsyncClient | None = None,
        request_timeout: float = 120.0,
    ) -> None:
        self.url = url
        self._token = token
        self._client_info = {"name": client_name, "version": client_version}
        self._http = http or httpx.AsyncClient(timeout=request_timeout)
        self._owns_http = http is None
        self._session_id: str | None = None
        self._protocol_version = PROTOCOL_VERSION
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._ids = itertools.count(1)

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": self._protocol_version,
        }
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _post(
        self, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any] | None:
        try:
            resp = await self._http.post(
                self.url,
                json=payload,
                headers=self._headers(),
                timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
            )
        except httpx.HTTPError as e:
            raise McpError(f"MCP request failed: {type(e).__name__}: {e}") from e
        if resp.status_code in (401, 403):
            raise McpAuthError(
                f"T3 rejected the MCP credential (HTTP {resp.status_code}); "
                "run `t3code-a2a login` on the host"
            )
        if resp.status_code == 404 and self._session_id:
            raise _SessionExpired()
        if "id" not in payload:  # notification
            if resp.status_code >= 400:
                raise McpError(f"MCP notification failed: HTTP {resp.status_code}")
            return None
        if resp.status_code >= 400:
            raise McpError(f"MCP request failed: HTTP {resp.status_code}: {resp.text[:500]}")
        if sid := resp.headers.get("mcp-session-id"):
            self._session_id = sid
        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            messages = _parse_sse(resp.text)
        else:
            body = resp.json()
            messages = body if isinstance(body, list) else [body]
        for msg in messages:
            if msg.get("id") == payload["id"] and ("result" in msg or "error" in msg):
                return msg
        raise McpError(f"no JSON-RPC response for request {payload['id']}")

    async def _initialize(self) -> None:
        self._session_id = None
        msg = await self._post(
            {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": self._client_info,
                },
            }
        )
        assert msg is not None
        if "error" in msg:
            raise McpError(f"initialize failed: {msg['error']}")
        self._protocol_version = msg["result"].get("protocolVersion", PROTOCOL_VERSION)
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    async def ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if not self._initialized:
                await self._initialize()

    async def request(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> Any:
        for attempt in range(2):
            await self.ensure_initialized()
            payload = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
            try:
                msg = await self._post(payload, timeout=timeout)
            except _SessionExpired:
                self._initialized = False
                if attempt == 0:
                    continue
                raise McpError("MCP session expired twice in a row") from None
            except McpAuthError:
                self._initialized = False
                raise
            assert msg is not None
            if "error" in msg:
                err = msg["error"]
                raise McpToolError(f"{method} failed: {err.get('message', err)}")
            return msg["result"]
        raise McpError("unreachable")

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, timeout: float | None = None
    ) -> Any:
        result = await self.request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout
        )
        return tool_result_payload(result)

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self.request("tools/list", {})
        return list(result.get("tools", []))


class _SessionExpired(Exception):
    pass
