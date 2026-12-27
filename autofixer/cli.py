"""Command-line entry point for autofixer (validate-profile, status, run, control, mcp)."""
import argparse
import json
import os
from pathlib import Path
import time
import tomllib
from typing import Any
from uuid import uuid4

from .control.http import ControlHttpServer
from .control.service import AuthContext, ControlService, TokenScope
from .core.budgets import BudgetManager, GlobalLimits
from .core.lease import KeeperLease, LocalLease
from .core.models import ProjectProfile
from .core.profiles import load_profile, load_profiles_dir, profile_json_schema
from .core.receipts import ReceiptStore
from .llm.executor import AuthorExecutor, ContainerLLMProvider
from .llm.router import ModelCatalog, ModelRouter, TierSpec
from .observability.journal import EventJournal
from .observability.logging import configure_logging
from .observability.store import StateStore
from .runners.docker_runner import DockerCandidateRunner
from .runners.plugin_runner import ExternalPluginRunner
from .runners.remote_runner import RemoteRunner
from .trackers.base import TrackerAdapter
from .trackers.forgejo_issues import ForgejoIssuesTracker
from .trackers.github_issues import GitHubIssuesTracker
from .trackers.poller import MultiBoardPoller
from .trackers.vibe import VibeTracker
from .vcs.hosting.bitbucket import BitbucketHostingProvider
from .vcs.hosting.forgejo import ForgejoHostingProvider
from .vcs.hosting.github import GitHubHostingProvider
from .workflows.engine import WorkflowEngine
from .workflows.self_repair import SelfRepairGuard


def _parse_repo_overrides(items: list[str] | None) -> dict[str, Path]:
    overrides: dict[str, Path] = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--repo override must be alias=path: {item!r}")
        alias, path = item.split("=", 1)
        overrides[alias.strip()] = Path(path.strip())
    return overrides


def _load_profiles(args: argparse.Namespace) -> list[ProjectProfile]:
    if getattr(args, "profiles_dir", None):
        return load_profiles_dir(args.profiles_dir)
    if getattr(args, "profile", None):
        return [load_profile(args.profile, repo_overrides=_parse_repo_overrides(getattr(args, "repo", None)))]
    return []


def _state_dir(args: argparse.Namespace, exec_cfg: dict[str, Any] | None = None) -> Path:
    raw = (
        getattr(args, "state_dir", None)
        or os.environ.get("AUTOFIXER_STATE_DIR")
        or ((exec_cfg or {}).get("runtime") or {}).get("state_dir")
        or "~/.local/state/autofixer"
    )
    return Path(raw).expanduser()


def _build_tracker(profile: ProjectProfile) -> TrackerAdapter:
    t = profile.tracker.type
    if t == "vibe":
        return VibeTracker(profile.tracker)
    if t == "github":
        return GitHubIssuesTracker(profile.tracker)
    if t == "forgejo":
        return ForgejoIssuesTracker(profile.tracker)
    raise ValueError(f"unsupported live tracker type: {t!r}")


def _build_runner(profile: ProjectProfile):
    kind = profile.runner.kind
    if kind == "docker":
        return DockerCandidateRunner(timeout_s=profile.runner.timeout_s)
    if kind == "plugin":
        return ExternalPluginRunner(Path(profile.runner.plugin_path), symbol=profile.runner.plugin_symbol)
    if kind == "remote":
        return RemoteRunner(
            profile.runner.remote_url,
            token_env=profile.runner.remote_token_env,
            timeout_s=profile.runner.timeout_s,
        )
    raise ValueError(f"unsupported runner kind: {kind!r}")


def _hosting_factory(provider: str):
    if provider == "github":
        return GitHubHostingProvider()
    if provider == "forgejo":
        return ForgejoHostingProvider()
    if provider == "bitbucket":
        return BitbucketHostingProvider()
    raise ValueError(f"unsupported hosting provider: {provider!r}")


def _run_poll_cycle(
    *,
    profiles: list[ProjectProfile],
    poller: MultiBoardPoller,
    store: StateStore,
    journal: EventJournal,
    budgets: BudgetManager,
    state_dir: Path,
    apply: bool = False,
    catalog: ModelCatalog | None = None,
) -> dict[str, Any]:
    by_board = {p.tracker.board_id: p for p in profiles}
    pending = poller.poll_once()
    summary: dict[str, Any] = {"boards": {}, "processed": []}

    for bid, tasks in pending.items():
        profile = by_board[bid]
        summary["boards"][bid] = {
            "project_id": profile.id,
            "pending": len(tasks),
            "keys": [t.key for t in tasks],
        }
        journal.emit(
            str(uuid4()),
            "board_poll",
            "confirmed",
            {"board_id": bid, "pending": len(tasks), "keys": [t.key for t in tasks[:20]]},
            project_id=profile.id,
        )

    for bid, health in poller.health.items():
        if bid not in summary["boards"]:
            profile = by_board[bid]
            summary["boards"][bid] = {
                "project_id": profile.id,
                "error": health.last_error or "backoff",
            }

    if not apply:
        return summary

    if catalog is None:
        raise ValueError("--models is required when --apply is set")
    executor = AuthorExecutor(catalog.network)
    executor.preflight()

    def provider_factory(tier: TierSpec):
        return ContainerLLMProvider(
            executor,
            name=tier.provider,
            model=tier.model,
            effort=tier.effort,
            endpoint=tier.endpoint,
        )

    router = ModelRouter(catalog, provider_factory, budgets=budgets)
    guard = SelfRepairGuard()

    for bid, tasks in pending.items():
        profile = by_board[bid]
        if budgets.is_paused(profile.id) or not tasks:
            continue
        adapter = poller.adapters[bid]
        receipt_store = ReceiptStore(state_dir / "receipts" / f"{profile.id}.json")
        for candidate in tasks:
            if receipt_store.is_quarantined(candidate.key):
                continue
            claimed_tuple = poller.claim_with_lease(bid, candidate)
            if claimed_tuple is None:
                continue
            claimed, lease, claim_token = claimed_tuple
            try:
                engine = WorkflowEngine(
                    router=router,
                    runner=_build_runner(profile),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    hosting_factory=_hosting_factory,
                    self_repair_guard=guard,
                )
                lease_key = f"{bid}:{claimed.key}"
                outcome = engine.execute(
                    profile,
                    claimed,
                    work_type="bug",
                    complexity="low",
                    receipt_store=receipt_store,
                    can_publish=lambda lk=lease_key, l=lease: (l.owned(lk) if l is not None else True),
                )
                adapter.post_comment(
                    claimed.key,
                    outcome.summary,
                    idempotency_key=f"autofixer-{claimed.key}-{claimed.version}-comment",
                )
                target_col = profile.tracker.review if outcome.success else profile.tracker.rework
                adapter.transition(
                    claimed,
                    target_col,
                    idempotency_key=f"autofixer-{claimed.key}-{claimed.version}-finish",
                )
                summary["processed"].append(
                    {"project_id": profile.id, "task_key": claimed.key, "status": outcome.status, "branch": outcome.branch}
                )
            finally:
                if lease is not None:
                    lease.close()
            break
    return summary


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
    p_status.add_argument("--execution", type=Path)

    p_run = sub.add_parser("run", help="Poll configured boards and optionally run autonomous workflows")
    p_run.add_argument("--profile", type=Path)
    p_run.add_argument("--profiles-dir", type=Path)
    p_run.add_argument("--repo", action="append")
    p_run.add_argument("--models", type=Path)
    p_run.add_argument("--execution", type=Path)
    p_run.add_argument("--state-dir", type=Path)
    p_run.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    p_run.add_argument("--apply", action="store_true", help="Allow claiming tasks, LLM calls, and branch publication")
    p_run.add_argument("--interval", type=int, default=120, help="Seconds between poll cycles")

    p_ctl = sub.add_parser("control", help="Start HTTP/OpenAPI/SSE Control API and embedded Web UI")
    p_ctl.add_argument("--profile", type=Path)
    p_ctl.add_argument("--profiles-dir", type=Path)
    p_ctl.add_argument("--repo", action="append")
    p_ctl.add_argument("--models", type=Path)
    p_ctl.add_argument("--state-dir", type=Path)
    p_ctl.add_argument("--execution", type=Path)
    p_ctl.add_argument("--host", default="127.0.0.1")
    p_ctl.add_argument("--port", type=int, default=8420)
    p_ctl.add_argument("--poll-interval", type=int, default=0, help="Optional background read-only poll interval (s)")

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

    exec_cfg: dict[str, Any] = {}
    if getattr(args, "execution", None) and args.execution.is_file():
        exec_cfg = tomllib.loads(args.execution.read_text(encoding="utf-8"))

    profiles = _load_profiles(args)
    sdir = _state_dir(args, exec_cfg)
    store = StateStore(sdir / "state.db")
    journal = EventJournal(store, component="worker" if args.command == "run" else "control")
    rt = exec_cfg.get("runtime") or {}
    budgets = BudgetManager(
        store,
        GlobalLimits(
            max_concurrency=int(rt.get("global_max_concurrency", 4)),
            daily_tokens=int(rt.get("global_daily_tokens", 5_000_000)),
            daily_cost_usd=float(rt.get("global_daily_cost_usd", 100.0)),
        ),
    )

    lease_backend = str(rt.get("lease_backend", "local"))

    def make_lease():
        return KeeperLease() if lease_backend == "keeper" else LocalLease(sdir / "leases")

    poller = MultiBoardPoller([_build_tracker(p) for p in profiles], lease_factory=make_lease) if profiles else None

    def poll_readonly() -> dict[str, Any]:
        if poller is None:
            return {"boards": {}, "processed": []}
        return _run_poll_cycle(
            profiles=profiles,
            poller=poller,
            store=store,
            journal=journal,
            budgets=budgets,
            state_dir=sdir,
            apply=False,
        )

    receipt_stores = {p.id: ReceiptStore(sdir / "receipts" / f"{p.id}.json") for p in profiles}
    service = ControlService(
        store=store,
        journal=journal,
        budgets=budgets,
        profiles=profiles,
        receipt_stores=receipt_stores,
        poll_handler=poll_readonly,
    )

    try:
        if args.command == "status":
            data = service.get_status(AuthContext(actor="cli", scope="read"))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "run":
            if not profiles or poller is None:
                parser.error("provide --profile or --profiles-dir")
            catalog = ModelCatalog.load(args.models) if args.models else None
            while True:
                result = _run_poll_cycle(
                    profiles=profiles,
                    poller=poller,
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    state_dir=sdir,
                    apply=args.apply,
                    catalog=catalog,
                )
                print(json.dumps(result, ensure_ascii=False))
                if args.once:
                    return 0
                time.sleep(max(5, args.interval))

        if args.command == "control":
            tokens: dict[str, TokenScope] = {}
            ctl = exec_cfg.get("control") or {}
            for env_name, scope in (
                (str(ctl.get("read_token_env", "AUTOFIXER_READ_TOKEN")), "read"),
                (str(ctl.get("intake_token_env", "AUTOFIXER_INTAKE_TOKEN")), "intake"),
                (str(ctl.get("control_token_env", "AUTOFIXER_CONTROL_TOKEN")), "control"),
            ):
                val = os.environ.get(env_name, "").strip()
                if val:
                    tokens[val] = scope  # type: ignore[assignment]
            host = args.host or str(ctl.get("host", "127.0.0.1"))
            port = args.port or int(ctl.get("port", 8420))
            if poller is not None and args.poll_interval > 0:
                import threading

                def _bg_poll() -> None:
                    while True:
                        try:
                            poll_readonly()
                        except Exception:
                            pass
                        time.sleep(max(10, args.poll_interval))

                threading.Thread(target=_bg_poll, daemon=True).start()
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
