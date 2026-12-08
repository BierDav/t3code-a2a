"""The ASGI app: agent card, A2A JSON-RPC and REST bindings, bearer auth."""

from __future__ import annotations

import hmac
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes import create_jsonrpc_routes, create_rest_routes
from a2a.server.tasks import DatabaseTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH, PROTOCOL_VERSION_1_0
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .bridge import T3Executor, TaskWriter, Tracker
from .config import Config, ConfigError
from .mcp_client import McpClient
from .oauth import CredentialSource
from .state import State
from .t3 import T3

log = logging.getLogger(__name__)

IO_MODES = ["text/plain", "application/json", "*/*"]
SKILL_ID = "t3-coding-task"
LEGACY_CARD_PATH = "/.well-known/agent.json"
PUBLIC_PATHS = {AGENT_CARD_WELL_KNOWN_PATH, LEGACY_CARD_PATH, "/healthz"}


def build_agent_card(cfg: Config) -> AgentCard:
    base = (cfg.server.public_url or f"http://{cfg.server.bind}:{cfg.server.port}").rstrip("/")
    card = AgentCard(
        name="T3 Code",
        description=(
            "Runs a coding task in T3 Code, the owner's coding-agent workspace, and returns "
            "the agent's reply, an optional structured result and every file it delivers. "
            "Tasks run for minutes: send with returnImmediately and poll tasks/get."
        ),
        version=__version__,
        provider=AgentProvider(
            organization="t3code-a2a", url="https://github.com/BierDav/t3code-a2a"
        ),
        supported_interfaces=[
            AgentInterface(
                url=base + "/", protocol_binding="JSONRPC", protocol_version=PROTOCOL_VERSION_1_0
            ),
            AgentInterface(
                url=base, protocol_binding="HTTP+JSON", protocol_version=PROTOCOL_VERSION_1_0
            ),
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=IO_MODES,
        default_output_modes=IO_MODES,
        skills=[
            AgentSkill(
                id=SKILL_ID,
                name="Coding task",
                description=(
                    "Any coding job: write, change or build code and return the result. "
                    "Text parts are the task; file parts are saved for the agent; data parts "
                    "are passed as JSON. Optional message metadata: `outputSchema` (JSON "
                    "Schema; the result comes back as a data artifact named `output`), "
                    "`model` (an allowed model id) and `title`. Every file the agent puts "
                    "into its output folder comes back as a file artifact."
                ),
                tags=["coding", "build", "t3code"],
                examples=[
                    "Build a device connector for the Shelly Pro 3EM and return the .wasm file.",
                    "Write the word pong into pong.txt.",
                ],
                input_modes=IO_MODES,
                output_modes=IO_MODES,
            )
        ],
    )
    if not cfg.server.allow_unauthenticated:
        card.security_schemes["bearer"].CopyFrom(
            SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    scheme="bearer", description="Static bearer token issued by the owner."
                )
            )
        )
        card.security_requirements.append(
            SecurityRequirement(schemes={"bearer": StringList(list=[])})
        )
    return card


class BearerAuth:
    def __init__(self, app: Any, token: str | None) -> None:
        self.app = app
        self.token = token.encode() if token else None

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] != "http"
            or self.token is None
            or (scope.get("method") in ("GET", "HEAD") and scope.get("path") in PUBLIC_PATHS)
        ):
            await self.app(scope, receive, send)
            return
        header = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                header = value
                break
        scheme, _, presented = header.partition(b" ")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(presented.strip(), self.token):
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="t3code-a2a"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class ImmediateRequestHandler(DefaultRequestHandler):
    """Answers message/send as soon as the task exists, whatever the client asked for."""

    async def on_message_send(self, params, context):  # type: ignore[override]
        params.configuration.return_immediately = True
        return await super().on_message_send(params, context)


def read_token(cfg: Config) -> str | None:
    if cfg.server.auth_token_file is None:
        if cfg.server.allow_unauthenticated:
            return None
        raise ConfigError(
            "server.auth_token_file is required (or set allow_unauthenticated = true for "
            "loopback testing)"
        )
    token = cfg.server.auth_token_file.read_text().strip()
    if len(token) < 16:
        raise ConfigError("the bearer token must be at least 16 characters")
    return token


def create_app(cfg: Config, *, mcp: McpClient | None = None) -> Starlette:
    token = read_token(cfg)
    cfg.server.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg.tasks_dir.mkdir(parents=True, exist_ok=True)
    creds = CredentialSource(cfg.credentials_file)
    mcp = mcp or McpClient(cfg.t3.mcp_url, creds.token, client_version=__version__)
    t3 = T3(mcp)
    state = State(cfg.server.state_dir / "bridge.sqlite")
    engine = create_async_engine(f"sqlite+aiosqlite:///{cfg.server.state_dir / 'a2a-tasks.sqlite'}")
    store = DatabaseTaskStore(engine)
    writer = TaskWriter(store)
    tracker = Tracker(cfg, t3, state, writer)
    executor = T3Executor(cfg, t3, state, tracker)
    card = build_agent_card(cfg)
    handler_cls = (
        ImmediateRequestHandler if cfg.server.force_return_immediately else DefaultRequestHandler
    )
    handler = handler_cls(
        agent_executor=executor,
        task_store=store,
        agent_card=card,
        interrupted_task_timeout=300,
    )

    @asynccontextmanager
    async def lifespan(app):
        await store.initialize()
        resumed = await tracker.resume()
        if resumed:
            log.info("following %d task(s) that were running before the restart", resumed)
        c = creds.current()
        if c is None:
            log.warning("no T3 credential at %s; run `t3code-a2a login`", cfg.credentials_file)
        elif c.expired():
            log.warning("the T3 credential expired; run `t3code-a2a login`")
        elif c.expires_in() < 5 * 86400:
            log.warning("the T3 credential expires in %.1f days", c.expires_in() / 86400)
        try:
            yield
        finally:
            await tracker.aclose()
            await mcp.aclose()
            await engine.dispose()
            state.close()

    card_dict = agent_card_to_dict(card)

    async def agent_card(_: Request) -> JSONResponse:
        return JSONResponse(card_dict)

    async def healthz(_: Request) -> JSONResponse:
        c = creds.current()
        t3_state = "missing" if c is None else ("expired" if c.expired() else "ok")
        body: dict[str, Any] = {"ok": True, "t3Credential": t3_state}
        if c is not None and not c.expired():
            body["t3CredentialExpiresAt"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(c.expires_at)
            )
        return JSONResponse(body)

    routes = [
        Route(AGENT_CARD_WELL_KNOWN_PATH, agent_card, methods=["GET"]),
        Route(LEGACY_CARD_PATH, agent_card, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
    ]
    routes += create_jsonrpc_routes(handler, rpc_url="/", enable_v0_3_compat=True)
    routes += create_rest_routes(handler, enable_v0_3_compat=True)
    app = Starlette(
        routes=routes, lifespan=lifespan, middleware=[Middleware(BearerAuth, token=token)]
    )
    app.state.bridge = {
        "state": state,
        "store": store,
        "tracker": tracker,
        "executor": executor,
        "card": card,
    }
    return app
