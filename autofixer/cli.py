"""Command-line entry point for autofixer (validate-profile, status, control, run, mcp)."""
import argparse
import json
import os
from pathlib import Path
import sys
import tomllib

from .core.budgets import BudgetManager, GlobalLimits
from .core.profiles import load_profile, load_profiles_dir, profile_json_schema
from .control.http import ControlHttpServer
from .control.service import AuthContext, ControlService, TokenScope
from .observability.journal import EventJournal
from .observability.logging import configure_logging
from .observability.store import StateStore


def _parse_repo_overrides(items: list[str] | None) -> dict[str, Path]:
    overrides: dict[str, Path] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--repo override must be alias=path: {item!r}")
        alias, path = item.split("=", 1)
        overrides[alias.strip()] = Path(path.strip())
    return overrides


def _load_profiles(args: argparse.Namespace) -> list:
    if getattr(args, "profiles_dir", None):
        return load_profiles_dir(args.profiles_dir)
    if getattr(args, "profile", None):
        return [load_profile(args.profile, repo_overrides=_parse_repo_overrides(getattr(args, "repo", None)))]
    return []


def _state_dir(args: argparse.Namespace) -> Path:
    raw = getattr(args, "state_dir", None) or os.environ.get("AUTOFIXER_STATE_DIR") or "~/.local/state/autofixer"
    return Path(raw).expanduser()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="autofixer", description="Universal autonomous multi-repo autofixer")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate-profile", help="Validate an external project profile TOML")
    p_val.add_argument("--profile", type=Path, help="Path to external profile TOML")
    p_val.add_argument("--profiles-dir", type=Path, help="Path to directory of external profiles")
    p_val.add_argument("--repo", action="append", help="Override repo path as alias=/abs/path")
    p_val.add_argument("--schema", action="store_true", help="Print profile JSON Schema")

    p_status = sub.add_parser("status", help="Show local runtime status and budgets")
    p_status.add_argument("--profile", type=Path)
    p_status.add_argument("--profiles-dir", type=Path)
    p_status.add_argument("--state-dir", type=Path)

    p_ctl = sub.add_parser("control", help="Start HTTP/OpenAPI/SSE Control API and embedded Web UI")
    p_ctl.add_argument("--profile", type=Path)
    p_ctl.add_argument("--profiles-dir", type=Path)
    p_ctl.add_argument("--state-dir", type=Path)
    p_ctl.add_argument("--execution", type=Path)
    p_ctl.add_argument("--host", default="127.0.0.1")
    p_ctl.add_argument("--port", type=int, default=8420)

    p_mcp = sub.add_parser("mcp", help="Run MCP server over stdio backed by ControlService")
    p_mcp.add_argument("--profile", type=Path)
    p_mcp.add_argument("--profiles-dir", type=Path)
    p_mcp.add_argument("--state-dir", type=Path)
    p_mcp.add_argument("--scope", choices=("read", "intake", "control"), default="read")

    args = parser.parse_args(argv)
    configure_logging(os.environ.get("AUTOFIXER_LOG_LEVEL", "INFO"))

    if args.command == "validate-profile":
        if args.schema:
            print(json.dumps(profile_json_schema(), indent=2))
            return 0
        profiles = _load_profiles(args)
        if not profiles:
            parser.error("provide --profile, --profiles-dir, or --schema")
        print(json.dumps({"valid": True, "projects": [p.id for p in profiles]}, ensure_ascii=False))
        return 0

    profiles = _load_profiles(args)
    store = StateStore(_state_dir(args) / "state.db")
    journal = EventJournal(store, component="control")
    budgets = BudgetManager(store, GlobalLimits())
    service = ControlService(store=store, journal=journal, budgets=budgets, profiles=profiles)

    try:
        if args.command == "status":
            data = service.get_status(AuthContext(actor="cli", scope="read"))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "control":
            tokens: dict[str, TokenScope] = {}
            for env_name, scope in (
                ("AUTOFIXER_READ_TOKEN", "read"),
                ("AUTOFIXER_INTAKE_TOKEN", "intake"),
                ("AUTOFIXER_CONTROL_TOKEN", "control"),
            ):
                val = os.environ.get(env_name, "").strip()
                if val:
                    tokens[val] = scope  # type: ignore[assignment]
            host, port = args.host, args.port
            if args.execution and args.execution.is_file():
                cfg = tomllib.loads(args.execution.read_text(encoding="utf-8"))
                ctl = cfg.get("control") or {}
                host = str(ctl.get("host", host))
                port = int(ctl.get("port", port))
            server = ControlHttpServer(service, tokens=tokens, host=host, port=port)
            server.serve_forever()
            return 0

        if args.command == "mcp":
            from .control.mcp import run_stdio_mcp

            run_stdio_mcp(service, AuthContext(actor="mcp", scope=args.scope))
            return 0
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
