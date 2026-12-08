"""Configuration: a TOML file, overridden by T3CODE_A2A_* environment variables.

See examples/config.toml for every key.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

RUNTIME_MODES = ("approval-required", "auto-accept-edits", "auto", "full-access")
ACCESS_LEVELS = ("read-only", "approval-required", "auto-accept-edits", "auto", "full-access")


class ConfigError(ValueError):
    pass


def default_state_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "t3code-a2a"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "t3code-a2a"


@dataclass
class ServerConfig:
    bind: str = "127.0.0.1"
    port: int = 8765
    # Base URL clients use to reach this server; goes into the agent card.
    public_url: str | None = None
    # File holding the inbound bearer token (one line). Required unless
    # allow_unauthenticated is true.
    auth_token_file: Path | None = None
    allow_unauthenticated: bool = False
    # Answer every message/send right away (as if the client set
    # returnImmediately), so no HTTP request waits for a T3 run.
    force_return_immediately: bool = True
    state_dir: Path = field(default_factory=default_state_dir)


@dataclass
class T3Config:
    mcp_url: str = "http://127.0.0.1:3773/mcp"
    credentials_file: Path | None = None  # default: <state_dir>/t3-credentials.json
    # T3 project the threads run in; empty means a new Scratch folder per thread.
    project_id: str | None = None
    runtime_mode: str = "approval-required"
    interaction_mode: str | None = None
    placement_profile: str | None = None
    title_prefix: str = "A2A: "
    # Long-poll length for t3_thread_wait (T3 allows at most 45000).
    wait_timeout_ms: int = 30000
    # Pause between status checks while a run is waiting for input.
    poll_interval_s: float = 5.0
    # Upload incoming files as T3 attachments too (images and files up to the
    # T3 limits). The files are always saved in the task folder as well.
    use_attachments: bool = False


@dataclass
class ModelsConfig:
    # id -> T3 modelSelection object ({instanceId|provider, model, options})
    allowed: dict[str, dict[str, Any]] = field(default_factory=dict)
    default: str | None = None


@dataclass
class PromptConfig:
    prefix: str = ""
    template_file: Path | None = None


@dataclass
class FilesConfig:
    max_input_bytes: int = 50 * 1024 * 1024
    max_artifact_bytes: int = 50 * 1024 * 1024


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    t3: T3Config = field(default_factory=T3Config)
    models: ModelsConfig = field(default_factory=ModelsConfig)
    prompt: PromptConfig = field(default_factory=PromptConfig)
    files: FilesConfig = field(default_factory=FilesConfig)

    @property
    def credentials_file(self) -> Path:
        return self.t3.credentials_file or (self.server.state_dir / "t3-credentials.json")

    @property
    def tasks_dir(self) -> Path:
        return self.server.state_dir / "tasks"

    def validate(self) -> None:
        if self.t3.runtime_mode not in RUNTIME_MODES:
            raise ConfigError(f"t3.runtime_mode must be one of {', '.join(RUNTIME_MODES)}")
        if not 1000 <= self.t3.wait_timeout_ms <= 45000:
            raise ConfigError("t3.wait_timeout_ms must be between 1000 and 45000")
        if self.models.default and self.models.default not in self.models.allowed:
            raise ConfigError(f"models.default {self.models.default!r} is not in models.allowed")
        for model_id, selection in self.models.allowed.items():
            if not isinstance(selection, dict) or "model" not in selection:
                raise ConfigError(f"models.allowed.{model_id} needs at least a `model` key")


def _path(value: Any) -> Path | None:
    if value in (None, ""):
        return None
    return Path(os.path.expanduser(str(value)))


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def load_config(path: str | os.PathLike[str] | None = None) -> Config:
    path = path or os.environ.get("T3CODE_A2A_CONFIG")
    raw: dict[str, Any] = {}
    if path:
        with open(os.path.expanduser(str(path)), "rb") as fh:
            raw = tomllib.load(fh)

    cfg = Config()
    s = raw.get("server", {})
    cfg.server.bind = s.get("bind", cfg.server.bind)
    cfg.server.port = int(s.get("port", cfg.server.port))
    cfg.server.public_url = s.get("public_url") or None
    cfg.server.auth_token_file = _path(s.get("auth_token_file"))
    cfg.server.allow_unauthenticated = bool(s.get("allow_unauthenticated", False))
    cfg.server.force_return_immediately = bool(s.get("force_return_immediately", True))
    if s.get("state_dir"):
        cfg.server.state_dir = _path(s["state_dir"])  # type: ignore[assignment]

    t = raw.get("t3", {})
    cfg.t3.mcp_url = t.get("mcp_url", cfg.t3.mcp_url)
    cfg.t3.credentials_file = _path(t.get("credentials_file"))
    cfg.t3.project_id = t.get("project_id") or None
    cfg.t3.runtime_mode = t.get("runtime_mode", cfg.t3.runtime_mode)
    cfg.t3.interaction_mode = t.get("interaction_mode") or None
    cfg.t3.placement_profile = t.get("placement_profile") or None
    cfg.t3.title_prefix = t.get("title_prefix", cfg.t3.title_prefix)
    cfg.t3.wait_timeout_ms = int(t.get("wait_timeout_ms", cfg.t3.wait_timeout_ms))
    cfg.t3.poll_interval_s = float(t.get("poll_interval_s", cfg.t3.poll_interval_s))
    cfg.t3.use_attachments = bool(t.get("use_attachments", False))

    m = raw.get("models", {})
    cfg.models.allowed = {k: dict(v) for k, v in (m.get("allowed") or {}).items()}
    cfg.models.default = m.get("default") or None

    p = raw.get("prompt", {})
    cfg.prompt.prefix = p.get("prefix", "")
    cfg.prompt.template_file = _path(p.get("template_file"))

    f = raw.get("files", {})
    cfg.files.max_input_bytes = int(f.get("max_input_bytes", cfg.files.max_input_bytes))
    cfg.files.max_artifact_bytes = int(f.get("max_artifact_bytes", cfg.files.max_artifact_bytes))

    env = os.environ
    if v := env.get("T3CODE_A2A_BIND"):
        cfg.server.bind = v
    if v := env.get("T3CODE_A2A_PORT"):
        cfg.server.port = int(v)
    if v := env.get("T3CODE_A2A_PUBLIC_URL"):
        cfg.server.public_url = v
    if v := env.get("T3CODE_A2A_AUTH_TOKEN_FILE"):
        cfg.server.auth_token_file = _path(v)
    if v := env.get("T3CODE_A2A_ALLOW_UNAUTHENTICATED"):
        cfg.server.allow_unauthenticated = _bool(v)
    if v := env.get("T3CODE_A2A_STATE_DIR"):
        cfg.server.state_dir = _path(v)  # type: ignore[assignment]
    if v := env.get("T3CODE_A2A_T3_MCP_URL"):
        cfg.t3.mcp_url = v
    if v := env.get("T3CODE_A2A_T3_CREDENTIALS_FILE"):
        cfg.t3.credentials_file = _path(v)
    if v := env.get("T3CODE_A2A_T3_PROJECT_ID"):
        cfg.t3.project_id = v
    if v := env.get("T3CODE_A2A_T3_RUNTIME_MODE"):
        cfg.t3.runtime_mode = v
    if v := env.get("T3CODE_A2A_PROMPT_TEMPLATE_FILE"):
        cfg.prompt.template_file = _path(v)

    cfg.validate()
    return cfg
