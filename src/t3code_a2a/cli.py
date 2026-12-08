"""t3code-a2a: serve | login | status | logout | card."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import time
import webbrowser
from pathlib import Path

from . import __version__
from .config import ACCESS_LEVELS, ConfigError, load_config
from .oauth import (
    LoginError,
    find_t3_cli,
    load_credentials,
    login_auto,
    login_with_browser,
    login_with_pairing_code,
    revoke,
    save_credentials,
)


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .app import create_app

    cfg = load_config(args.config)
    if args.bind:
        cfg.server.bind = args.bind
    if args.port:
        cfg.server.port = args.port
    app = create_app(cfg)
    uvicorn.run(
        app,
        host=cfg.server.bind,
        port=cfg.server.port,
        log_level=args.log_level.lower(),
        proxy_headers=False,
        server_header=False,
    )
    return 0


def _login(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    mcp_url = args.mcp_url or cfg.t3.mcp_url
    path = cfg.credentials_file
    previous = load_credentials(path)
    if (
        args.renew_before_days is not None
        and previous is not None
        and previous.mcp_url == mcp_url
        and previous.access == args.access
        and previous.expires_in() > args.renew_before_days * 86400
    ):
        print(f"The T3 credential is valid for {previous.expires_in() / 86400:.1f} more days.")
        return 0
    try:
        if args.auto:
            creds = login_auto(
                mcp_url, t3_cli=find_t3_cli(args.t3), access=args.access, label=args.label
            )
        elif args.browser:
            creds = login_with_browser(
                mcp_url, access=args.access, open_browser=None if args.no_open else webbrowser.open
            )
        else:
            code = None
            if args.pairing_code_file:
                code = Path(args.pairing_code_file).read_text().strip()
            elif os.environ.get("T3_PAIRING_CODE"):
                code = os.environ["T3_PAIRING_CODE"].strip()
            elif sys.stdin.isatty():
                print(
                    "Create a pairing code in T3 Code (Settings -> Sharing & access -> "
                    f"pairing code, access: {args.access}) and paste it here."
                )
                code = getpass.getpass("Pairing code: ").strip()
            if not code:
                print(
                    "No pairing code given (use --pairing-code-file, T3_PAIRING_CODE, "
                    "a terminal, or --browser).",
                    file=sys.stderr,
                )
                return 2
            creds = login_with_pairing_code(mcp_url, code, access=args.access)
    except LoginError as e:
        print(f"login failed: {e}", file=sys.stderr)
        return 1
    save_credentials(path, creds)
    if previous is not None and previous.access_token != creds.access_token:
        try:
            revoke(previous)
        except Exception:  # noqa: BLE001 - the old session runs out by itself
            pass
    days = creds.expires_in() / 86400
    print(
        f"Signed in to {mcp_url} ({creds.access}); credential saved to {path}, "
        f"valid for {days:.0f} days."
    )
    return 0


def _status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    creds = load_credentials(cfg.credentials_file)
    if creds is None:
        print(f"No T3 credential at {cfg.credentials_file}. Run `t3code-a2a login`.")
        return 1
    left = creds.expires_in()
    expiry = time.strftime("%Y-%m-%d %H:%M", time.localtime(creds.expires_at))
    state = "expired" if left <= 0 else f"valid for {left / 86400:.1f} more days"
    print(
        f"T3 MCP: {creds.mcp_url}\nAccess: {creds.access} ({creds.scope})\n"
        f"Expires: {expiry} ({state})\nFile: {cfg.credentials_file}"
    )
    return 0 if left > 0 else 1


def _logout(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    creds = load_credentials(cfg.credentials_file)
    if creds is None:
        print("Not signed in.")
        return 0
    try:
        ok = revoke(creds)
    except Exception as e:  # noqa: BLE001
        print(f"could not revoke at T3 ({e}); removing the local file anyway", file=sys.stderr)
        ok = False
    cfg.credentials_file.unlink(missing_ok=True)
    print("Signed out" + ("" if ok else " (locally)") + ".")
    return 0


def _card(args: argparse.Namespace) -> int:
    from a2a.server.request_handlers.response_helpers import agent_card_to_dict

    from .app import build_agent_card

    cfg = load_config(args.config)
    print(json.dumps(agent_card_to_dict(build_agent_card(cfg)), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="t3code-a2a", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-c", "--config", help="TOML config (default: $T3CODE_A2A_CONFIG)")
    parser.add_argument("--log-level", default=os.environ.get("T3CODE_A2A_LOG_LEVEL", "INFO"))
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the A2A server")
    p.add_argument("--bind")
    p.add_argument("--port", type=int)
    p.set_defaults(func=_serve)

    p = sub.add_parser(
        "login", help="sign in to T3 Code's MCP server (one time, then every 30 days)"
    )
    p.add_argument("--mcp-url", help="default: t3.mcp_url from the config")
    p.add_argument(
        "--access",
        default="approval-required",
        choices=ACCESS_LEVELS,
        help="access level to request (default: approval-required, 'Supervised')",
    )
    p.add_argument("--pairing-code-file", help="read the pairing code from this file")
    p.add_argument(
        "--browser",
        action="store_true",
        help="approve on T3's sign-in page instead of entering a pairing code here",
    )
    p.add_argument("--no-open", action="store_true", help="with --browser: only print the URL")
    p.add_argument(
        "--auto",
        action="store_true",
        help="on T3's own machine: mint the pairing code with the owner's `t3` CLI",
    )
    p.add_argument(
        "--t3", help="with --auto: the t3 CLI (default: $T3CODE_A2A_T3_CLI, ~/.t3/bin/t3)"
    )
    p.add_argument("--label", default="t3code-a2a", help="session name shown in T3")
    p.add_argument(
        "--renew-before-days",
        type=float,
        help="do nothing while the stored credential is valid for longer than this",
    )
    p.set_defaults(func=_login)

    p = sub.add_parser("status", help="show the stored T3 credential's state")
    p.set_defaults(func=_status)

    p = sub.add_parser("logout", help="revoke and delete the stored T3 credential")
    p.set_defaults(func=_logout)

    p = sub.add_parser("card", help="print the agent card")
    p.set_defaults(func=_card)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # One line per request would drown the log in t3_thread_wait long-polls.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
