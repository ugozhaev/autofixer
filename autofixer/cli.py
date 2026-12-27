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
from .core.budgets import BudgetManager, GlobalLimits, is_task_stale, order_tasks_fresh_first
from .core.lease import KeeperLease, LocalLease
from .core.models import MonitorConfig, ProjectProfile
from .core.profiles import load_profile, load_profiles_dir, profile_json_schema
from .core.receipts import ReceiptStore
from .llm.executor import AuthorExecutor, ContainerLLMProvider
from .llm.router import ModelCatalog, ModelRouter, TierSpec
from .monitors.base import LogMonitorSource
from .monitors.dedup import ErrorDeduplicator
from .monitors.intake import MonitorIntakePipeline
from .monitors.sources.builtin import ClickHouseLogsSource, DockerLogsSource, FileTailSource, SentryIssuesSource
from .observability.journal import EventJournal, EventSink
from .observability.logging import configure_logging
from .observability.sinks.clickhouse import ClickHouseSink
from .observability.sinks.otlp import OtlpSink
from .observability.sinks.sentry import SentryHook
from .observability.store import StateStore
from .runners.docker_runner import DockerCandidateRunner
from .runners.plugin_runner import ExternalPluginRunner
from .runners.remote_runner import RemoteRunner
from .trackers.base import TrackerAdapter
from .trackers.forgejo_issues import ForgejoIssuesTracker
from .trackers.github_issues import GitHubIssuesTracker
from .trackers.outbox import flush_tracker_outbox, safe_post_comment, safe_transition
from .trackers.poller import MultiBoardPoller
from .trackers.vibe import VibeTracker
from .triage.classifier import TaskClassifier
from .triage.formalizer import TicketFormalizer
from .vcs.hosting.bitbucket import BitbucketHostingProvider
from .vcs.hosting.forgejo import ForgejoHostingProvider
from .vcs.hosting.github import GitHubHostingProvider
from .workflows.auditor import TicketAuditor
from .workflows.engine import WorkflowEngine, WorkflowOutcome
from .workflows.explorer import RepoExplorer
from .workflows.supervisor import SupervisorEngine
from .workflows.self_repair import SelfRepairGuard
from .workflows.sprints import build_sprint_summary, refill_active_sprint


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


def build_observability_sinks(exec_cfg: dict[str, Any], state_dir: Path) -> tuple[list[EventSink], SentryHook | None]:
    obs = exec_cfg.get("observability") or {}
    sinks: list[EventSink] = []

    ch_cfg = obs.get("clickhouse") or {}
    if ch_cfg.get("enabled") and ch_cfg.get("url"):
        user = str(ch_cfg.get("username", ""))
        pw_env = str(ch_cfg.get("password_env", ""))
        pw = os.environ.get(pw_env, "") if pw_env else str(ch_cfg.get("password", ""))
        sinks.append(
            ClickHouseSink(
                spool_dir=state_dir / "spool/clickhouse",
                url=str(ch_cfg["url"]),
                database=str(ch_cfg.get("database", "autofixer")),
                table=str(ch_cfg.get("table", "operation_events")),
                username=user,
                password=pw,
            )
        )

    otlp_cfg = obs.get("otlp") or {}
    if otlp_cfg.get("enabled") and otlp_cfg.get("endpoint"):
        headers: dict[str, str] = {}
        auth_env = str(otlp_cfg.get("auth_header_env", "")).strip()
        if auth_env and os.environ.get(auth_env):
            headers["Authorization"] = os.environ[auth_env].strip()
        sinks.append(
            OtlpSink(
                endpoint=str(otlp_cfg["endpoint"]),
                service_name=str(otlp_cfg.get("service_name", "autofixer")),
                headers=headers,
                include_sanitized_prompts=bool(otlp_cfg.get("include_sanitized_prompts", False)),
            )
        )

    sentry_hook: SentryHook | None = None
    sentry_cfg = obs.get("sentry") or {}
    if sentry_cfg.get("enabled"):
        dsn_env = str(sentry_cfg.get("dsn_env", "AUTOFIXER_SENTRY_DSN")).strip()
        dsn = os.environ.get(dsn_env, "").strip() if dsn_env else ""
        if dsn:
            sentry_hook = SentryHook(dsn, environment=str(sentry_cfg.get("environment", "production")))

    return sinks, sentry_hook


def _build_monitor_source(cfg: MonitorConfig) -> LogMonitorSource:
    if cfg.source == "file_tail":
        return FileTailSource()
    if cfg.source == "docker_logs":
        return DockerLogsSource()
    if cfg.source == "clickhouse_logs":
        return ClickHouseLogsSource()
    if cfg.source == "sentry_issues":
        return SentryIssuesSource()
    raise ValueError(f"unsupported monitor source: {cfg.source!r}")


def _build_tracker(profile: ProjectProfile) -> TrackerAdapter:
    t = profile.tracker.type
    if t == "vibe":
        return VibeTracker(profile.tracker, use_active_sprint=profile.sprint.use_active_sprint)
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


_WORK_TYPE_TO_TASK_TYPE = {
    "bug": "Bug",
    "feature": "Feature",
    "chore": "Task",
    "research": "Task",
}


def make_intake_handler(
    profiles: list[ProjectProfile],
    trackers_by_board: dict[str, TrackerAdapter],
    *,
    router: ModelRouter | None = None,
):
    """Build a ControlService intake_handler that formalizes and creates board tickets."""
    by_id = {p.id: p for p in profiles}
    formalizer = TicketFormalizer(router=router)

    def _handle(
        source: str,
        actor: str,
        project_id: str,
        text: str,
        *,
        labels: tuple[str, ...] = (),
        task_type: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        profile = by_id.get(project_id)
        if profile is None:
            raise ValueError(f"unknown project_id for ticket creation: {project_id!r}")
        tracker = trackers_by_board.get(profile.tracker.board_id)
        if tracker is None:
            raise ValueError(f"tracker not configured for board: {profile.tracker.board_id!r}")
        draft = formalizer.from_message(profile, text, run_id=str(uuid4()))
        merged_labels = tuple(dict.fromkeys([*labels, *draft.labels])) if labels else (draft.labels or profile.tracker.labels)
        eff_type = task_type or _WORK_TYPE_TO_TASK_TYPE.get(draft.work_type, "Bug")
        description = f"Source: `{source}` (`{actor}`)\n\n{draft.description}"
        if isinstance(tracker, VibeTracker):
            created = tracker.create_task(
                title=draft.title,
                description=description,
                labels=merged_labels,
                task_type=eff_type,
                idempotency_key=idempotency_key,
            )
        else:
            created = tracker.create_task(
                title=draft.title,
                description=description,
                labels=merged_labels,
                task_type=eff_type,
            )
        return {"ticket_key": created.key, "project_id": profile.id, "ticket_url": created.url}

    return _handle


def _build_optional_router(models_path: Path | None, budgets: BudgetManager) -> ModelRouter | None:
    if models_path is None:
        return None
    catalog = ModelCatalog.load(models_path)
    executor = AuthorExecutor(catalog.network)

    def provider_factory(tier: TierSpec):
        return ContainerLLMProvider(
            executor,
            name=tier.provider,
            model=tier.model,
            effort=tier.effort,
            endpoint=tier.endpoint,
            auth_file=Path(tier.auth_path).expanduser() if tier.auth_path else None,
        )

    return ModelRouter(catalog, provider_factory, budgets=budgets)


def _apply_outcome_to_board(
    adapter: TrackerAdapter,
    profile: ProjectProfile,
    claimed: Any,
    outcome: WorkflowOutcome,
    *,
    store: StateStore | None = None,
) -> None:
    """Post outcome summary and transition card to review, rework, or optional approval column."""
    if outcome.status == "awaiting_approval":
        comment = (
            f"Awaiting approval ({outcome.approval_id}): {outcome.summary}"
            if outcome.approval_id
            else f"Awaiting approval: {outcome.summary}"
        )
        c_idem = f"autofixer-{claimed.key}-{claimed.version}-approval-comment"
        t_idem = f"autofixer-{claimed.key}-{claimed.version}-approval"
        if store is not None:
            safe_post_comment(
                store,
                adapter,
                project_id=profile.id,
                board_id=profile.tracker.board_id,
                task_key=claimed.key,
                body=comment,
                idempotency_key=c_idem,
            )
            if profile.tracker.approval:
                safe_transition(
                    store,
                    adapter,
                    project_id=profile.id,
                    board_id=profile.tracker.board_id,
                    task=claimed,
                    task_key=claimed.key,
                    target_column=profile.tracker.approval,
                    idempotency_key=t_idem,
                )
        else:
            adapter.post_comment(claimed.key, comment, idempotency_key=c_idem)
            if profile.tracker.approval:
                adapter.transition(claimed, profile.tracker.approval, idempotency_key=t_idem)
        return

    c_idem = f"autofixer-{claimed.key}-{claimed.version}-comment"
    t_idem = f"autofixer-{claimed.key}-{claimed.version}-finish"
    target_col = profile.tracker.review if outcome.success else profile.tracker.rework
    if store is not None:
        safe_post_comment(
            store,
            adapter,
            project_id=profile.id,
            board_id=profile.tracker.board_id,
            task_key=claimed.key,
            body=outcome.summary,
            idempotency_key=c_idem,
        )
        safe_transition(
            store,
            adapter,
            project_id=profile.id,
            board_id=profile.tracker.board_id,
            task=claimed,
            task_key=claimed.key,
            target_column=target_col,
            idempotency_key=t_idem,
        )
    else:
        adapter.post_comment(claimed.key, outcome.summary, idempotency_key=c_idem)
        adapter.transition(claimed, target_col, idempotency_key=t_idem)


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
    by_board: dict[str, list[ProjectProfile]] = {}
    for p in profiles:
        by_board.setdefault(p.tracker.board_id, []).append(p)

    pending = poller.poll_once()
    summary: dict[str, Any] = {"boards": {}, "monitors": {}, "processed": []}
    summary["outbox"] = flush_tracker_outbox(
        store,
        poller.adapters,
        healthy_boards=set(pending.keys()),
        journal=journal,
    )

    # Run configured log monitors (deduped & sanitized)
    monitor_pipe = MonitorIntakePipeline(store=store, journal=journal, dedup=ErrorDeduplicator(store))
    for profile in profiles:
        if not profile.monitors or budgets.is_paused(profile.id):
            continue
        adapter = poller.adapters[profile.tracker.board_id]
        for mcfg in profile.monitors:
            try:
                mres = monitor_pipe.process_monitor(profile, mcfg, _build_monitor_source(mcfg), adapter)
                summary["monitors"][f"{profile.id}:{mcfg.name}"] = {
                    "created": list(mres.created_tickets),
                    "proposed": list(mres.proposed_approvals),
                    "suppressed": mres.suppressed,
                    "storm_tripped": mres.storm_tripped,
                }
            except Exception as exc:
                summary["monitors"][f"{profile.id}:{mcfg.name}"] = {"error": f"{type(exc).__name__}: {exc}"}

    for bid, tasks in pending.items():
        board_profiles = by_board[bid]
        summary["boards"][bid] = {
            "projects": [p.id for p in board_profiles],
            "pending": len(tasks),
            "keys": [t.key for t in tasks],
        }
        journal.emit(
            str(uuid4()),
            "board_poll",
            "confirmed",
            {"board_id": bid, "pending": len(tasks), "keys": [t.key for t in tasks[:20]]},
            project_id=board_profiles[0].id,
        )

    for bid, health in poller.health.items():
        if bid not in summary["boards"]:
            board_profiles = by_board[bid]
            summary["boards"][bid] = {
                "projects": [p.id for p in board_profiles],
                "error": health.last_error or "backoff",
            }

    if not apply:
        return summary

    # Auto-refill active sprints once per board before claiming tasks
    refilled_boards: set[str] = set()
    summary["sprints"] = {}
    for profile in profiles:
        bid = profile.tracker.board_id
        if bid in refilled_boards or not profile.sprint.refill_enabled:
            continue
        refilled_boards.add(bid)
        adapter = poller.adapters[bid]
        try:
            summary["sprints"][bid] = refill_active_sprint(profile, adapter, budgets, dry_run=False)
        except Exception as exc:
            summary["sprints"][bid] = {"error": f"{type(exc).__name__}: {exc}"}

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
            auth_file=Path(tier.auth_path).expanduser() if tier.auth_path else None,
        )

    router = ModelRouter(catalog, provider_factory, budgets=budgets)
    classifier = TaskClassifier(router)
    explorer = RepoExplorer(router)
    auditor = TicketAuditor(router)
    guard = SelfRepairGuard()

    for bid, tasks in pending.items():
        board_profiles = by_board[bid]
        if not tasks or all(budgets.is_paused(p.id) for p in board_profiles):
            continue
        adapter = poller.adapters[bid]
        stale_days = min(p.backlog.stale_after_days for p in board_profiles)
        ordered_tasks = order_tasks_fresh_first(tasks, stale_days)
        for candidate in ordered_tasks:
            profile = board_profiles[0]
            work_type = "bug"
            complexity = "low"
            if len(board_profiles) > 1 or profile.tracker.shared_board:
                decision = classifier.classify(candidate, board_profiles, run_id=str(uuid4()))
                if decision.needs_confirmation:
                    approval_id = f"triage-{bid}-{candidate.key}"
                    store.create_approval(
                        approval_id,
                        run_id=approval_id,
                        project_id=decision.project_id or profile.id,
                        kind="triage_confirm",
                        payload={"task_key": candidate.key, "decision": decision.project_id, "work_type": decision.work_type, "confidence": decision.confidence},
                    )
                    approval_col = next((p.tracker.approval for p in board_profiles if p.tracker.approval), "")
                    if approval_col:
                        safe_post_comment(
                            store,
                            adapter,
                            project_id=decision.project_id or profile.id,
                            board_id=bid,
                            task_key=candidate.key,
                            body=f"Awaiting triage approval ({approval_id}): suggested project={decision.project_id or 'unknown'}, work_type={decision.work_type}, confidence={decision.confidence:.2f}.",
                            idempotency_key=f"autofixer-{candidate.key}-{candidate.version}-triage-comment",
                        )
                        safe_transition(
                            store,
                            adapter,
                            project_id=decision.project_id or profile.id,
                            board_id=bid,
                            task=candidate,
                            task_key=candidate.key,
                            target_column=approval_col,
                            idempotency_key=f"autofixer-{candidate.key}-{candidate.version}-triage-approval",
                        )
                    continue
                profile = next(p for p in board_profiles if p.id == decision.project_id)
                work_type = decision.work_type
                complexity = decision.complexity

            if budgets.is_paused(profile.id):
                continue
            if candidate.task_type in profile.backlog.skip_task_types:
                continue
            is_stale = is_task_stale(candidate, profile.backlog.stale_after_days)
            if is_stale and not budgets.is_backlog_quota_available(profile.id, profile.backlog):
                continue
            receipt_store = ReceiptStore(state_dir / "receipts" / f"{profile.id}.json")
            if receipt_store.is_quarantined(candidate.key):
                continue
            claimed_tuple = poller.claim_with_lease(bid, candidate)
            if claimed_tuple is None:
                continue
            claimed, lease, _ = claimed_tuple
            try:
                engine = WorkflowEngine(
                    router=router,
                    runner=_build_runner(profile),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    explorer=explorer,
                    auditor=auditor,
                    hosting_factory=_hosting_factory,
                    self_repair_guard=guard,
                )
                lease_key = f"{bid}:{claimed.key}"

                def _check_owned() -> bool:
                    return lease.owned(lease_key) if lease is not None else True

                outcome = engine.execute(
                    profile,
                    claimed,
                    work_type=work_type,  # type: ignore[arg-type]
                    complexity=complexity,  # type: ignore[arg-type]
                    receipt_store=receipt_store,
                    can_publish=_check_owned,
                    is_backlog=is_stale,
                    tracker=adapter,
                )
                _apply_outcome_to_board(adapter, profile, claimed, outcome, store=store)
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
    p_mcp.add_argument("--execution", type=Path)
    p_mcp.add_argument("--scope", choices=("read", "intake", "control"), default="read")

    p_tg = sub.add_parser("telegram", help="Run Telegram bot gateway over ControlService")
    p_tg.add_argument("--profile", type=Path)
    p_tg.add_argument("--profiles-dir", type=Path)
    p_tg.add_argument("--models", type=Path)
    p_tg.add_argument("--channels", type=Path, help="Optional external TOML file with [[telegram.channels]] rules")
    p_tg.add_argument("--state-dir", type=Path)
    p_tg.add_argument("--execution", type=Path)
    p_tg.add_argument("--once", action="store_true", help="Poll Telegram updates once and exit")
    p_tg.add_argument("--poll-timeout", type=int, default=25)

    p_imp = sub.add_parser("import-chat", help="Backfill historical messages from Telegram Desktop JSON export")
    p_imp.add_argument("--file", type=Path, required=True, help="Path to Telegram Desktop result.json export")
    p_imp.add_argument("--profile", type=Path)
    p_imp.add_argument("--profiles-dir", type=Path)
    p_imp.add_argument("--models", type=Path)
    p_imp.add_argument("--channels", type=Path, help="Optional external TOML file with [[telegram.channels]] rules")
    p_imp.add_argument("--channel", default="", help="Specific channel rule id to apply")
    p_imp.add_argument("--chat-id", default="", help="Override normalized chat_id from export")
    p_imp.add_argument("--since", default="", help="Only inspect messages on or after ISO date/timestamp")
    p_imp.add_argument("--limit", type=int, default=0, help="Maximum matched messages to process (0 = unlimited)")
    p_imp.add_argument("--apply", action="store_true", help="Create ideas/tickets (default is read-only dry-run)")
    p_imp.add_argument("--reply", action="store_true", help="Opt-in: post reply messages in Telegram for created items")
    p_imp.add_argument("--state-dir", type=Path)
    p_imp.add_argument("--execution", type=Path)

    p_aud = sub.add_parser("audit", help="Run read-only pre-flight staleness audits over pending board tasks")
    p_aud.add_argument("--profile", type=Path)
    p_aud.add_argument("--profiles-dir", type=Path)
    p_aud.add_argument("--repo", action="append")
    p_aud.add_argument("--models", type=Path, required=True)
    p_aud.add_argument("--limit", type=int, default=10, help="Maximum pending tasks to audit per project")
    p_aud.add_argument("--state-dir", type=Path)
    p_aud.add_argument("--execution", type=Path)

    p_spr = sub.add_parser("sprint", help="Inspect or refill active sprints on sprint-enabled boards")
    p_spr.add_argument("action", choices=("status", "refill"))
    p_spr.add_argument("--profile", type=Path)
    p_spr.add_argument("--profiles-dir", type=Path)
    p_spr.add_argument("--project", default="", help="Optional project_id filter")
    p_spr.add_argument("--apply", action="store_true", help="For refill: apply sprint moves (default is dry-run)")
    p_spr.add_argument("--state-dir", type=Path)
    p_spr.add_argument("--execution", type=Path)

    p_sup = sub.add_parser("supervisor", help="Run autonomous supervisor sweep (stale runs, MCP follow-ups, unblocks, self-repair, alerts)")
    p_sup.add_argument("--profile", type=Path)
    p_sup.add_argument("--profiles-dir", type=Path)
    p_sup.add_argument("--models", type=Path)
    p_sup.add_argument("--apply", action="store_true", help="Apply Level-1 actions and send Level-2 alerts (default is dry-run)")
    p_sup.add_argument("--stale-minutes", type=int, default=45)
    p_sup.add_argument("--failure-threshold", type=int, default=2)
    p_sup.add_argument("--state-dir", type=Path)
    p_sup.add_argument("--execution", type=Path)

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
    sinks, sentry_hook = build_observability_sinks(exec_cfg, sdir)
    store = StateStore(sdir / "state.db")
    journal = EventJournal(store, component="worker" if args.command == "run" else "control", sinks=sinks)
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

    # Deduplicate trackers by board_id so shared boards are polled once
    unique_trackers: dict[str, TrackerAdapter] = {}
    for p in profiles:
        if p.tracker.board_id not in unique_trackers:
            unique_trackers[p.tracker.board_id] = _build_tracker(p)
    poller = MultiBoardPoller(list(unique_trackers.values()), lease_factory=make_lease) if unique_trackers else None

    def poll_readonly() -> dict[str, Any]:
        if poller is None:
            return {"boards": {}, "monitors": {}, "processed": []}
        return _run_poll_cycle(
            profiles=profiles,
            poller=poller,
            store=store,
            journal=journal,
            budgets=budgets,
            state_dir=sdir,
            apply=False,
        )

    optional_router = _build_optional_router(getattr(args, "models", None), budgets)
    intake_handler = (
        make_intake_handler(profiles, unique_trackers, router=optional_router)
        if profiles and unique_trackers
        else None
    )
    def sprint_handler(action: str, project_id: str, dry_run: bool) -> dict[str, Any]:
        selected = [p for p in profiles if not project_id or p.id == project_id]
        if project_id and not selected:
            raise ValueError(f"unknown project_id: {project_id!r}")
        items: list[dict[str, Any]] = []
        seen_boards: set[str] = set()
        for p in selected:
            adapter = unique_trackers[p.tracker.board_id]
            if action == "status":
                items.append(build_sprint_summary(p, adapter, store))
            elif action == "refill":
                if p.tracker.board_id in seen_boards:
                    continue
                seen_boards.add(p.tracker.board_id)
                items.append(refill_active_sprint(p, adapter, budgets, dry_run=dry_run))
        return {"ok": True, "action": action, "items": items}

    def approval_resume_handler(project_id: str, task_key: str, kind: str) -> dict[str, Any]:
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"resumed": False, "reason": f"unknown project {project_id}"}
        adapter = unique_trackers.get(prof.tracker.board_id)
        if adapter is None:
            return {"resumed": False, "reason": "tracker not available"}
        posted = safe_post_comment(
            store,
            adapter,
            project_id=project_id,
            board_id=prof.tracker.board_id,
            task_key=task_key,
            body=f"Одобрено ({kind}) — возвращено в колонку «{prof.tracker.todo}» для продолжения работы.",
            idempotency_key=f"autofixer-{task_key}-{kind}-approved-resume-comment",
        )
        moved = safe_transition(
            store,
            adapter,
            project_id=project_id,
            board_id=prof.tracker.board_id,
            task=None,
            task_key=task_key,
            target_column=prof.tracker.todo,
            idempotency_key=f"autofixer-{task_key}-{kind}-approved-resume",
        )
        return {
            "resumed": posted and moved,
            "queued": not (posted and moved),
            "task_key": task_key,
            "moved_to": prof.tracker.todo,
        }

    def merge_post_hook(project_id: str, task_key: str, pr_urls: dict[str, str], actor: str) -> dict[str, Any]:
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"commented": False, "unblocked": []}
        adapter = unique_trackers.get(prof.tracker.board_id)
        commented = False
        unblocked: list[str] = []
        if adapter is not None:
            pr_lines = "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_urls.items()))
            commented = safe_post_comment(
                store,
                adapter,
                project_id=project_id,
                board_id=prof.tracker.board_id,
                task_key=task_key,
                body=f"Все PR по задаче смерджены оператором ({actor}):\n{pr_lines}",
                idempotency_key=f"autofixer-{task_key}-merged-{actor}",
            )
            for dep in store.list_dependencies(status="waiting", project_id=project_id):
                if str(dep.get("blocker_key") or "") != task_key:
                    continue
                is_dup = str(dep.get("reason") or "") == "duplicate_of"
                target_col = prof.tracker.review if is_dup else prof.tracker.todo
                blocked_key = str(dep["blocked_key"])
                msg_txt = (
                    f"Общее исправление по связанной задаче {task_key} смерджено оператором ({actor}):\n{pr_lines}\nПеревожу {blocked_key} в «{target_col}» для проверки."
                    if is_dup
                    else f"Блокер {task_key} смерджен; возвращаю {blocked_key} в «{target_col}» для продолжения."
                )
                safe_post_comment(
                    store,
                    adapter,
                    project_id=project_id,
                    board_id=prof.tracker.board_id,
                    task_key=blocked_key,
                    body=msg_txt,
                    idempotency_key=f"autofixer-unblock-merge-comment-{dep['dep_id']}",
                )
                safe_transition(
                    store,
                    adapter,
                    project_id=project_id,
                    board_id=prof.tracker.board_id,
                    task=None,
                    task_key=blocked_key,
                    target_column=target_col,
                    idempotency_key=f"autofixer-unblock-merge-move-{dep['dep_id']}",
                )
                store.mark_dependency_unblocked(str(dep["dep_id"]))
                unblocked.append(blocked_key)
        return {"commented": commented, "unblocked": unblocked}

    receipt_stores = {p.id: ReceiptStore(sdir / "receipts" / f"{p.id}.json") for p in profiles}
    service = ControlService(
        store=store,
        journal=journal,
        budgets=budgets,
        profiles=profiles,
        receipt_stores=receipt_stores,
        intake_handler=intake_handler,
        poll_handler=poll_readonly,
        sprint_handler=sprint_handler,
        approval_resume_handler=approval_resume_handler,
        hosting_factory=_hosting_factory,
        merge_post_hook=merge_post_hook,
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
                        except Exception as exc:
                            if sentry_hook is not None:
                                sentry_hook.capture_exception(exc, tags={"component": "control_poller"})
                        time.sleep(max(10, args.poll_interval))

                threading.Thread(target=_bg_poll, daemon=True).start()
            server = ControlHttpServer(service, tokens=tokens, host=host, port=port)
            server.serve_forever()
            return 0

        if args.command == "mcp":
            from .control.mcp import run_stdio_mcp

            run_stdio_mcp(service, AuthContext(actor="mcp", scope=args.scope))
            return 0

        if args.command == "telegram":
            from .messengers.base import MessengerGateway
            from .messengers.channels import (
                ChannelMatcher,
                load_channel_rules_file,
                load_channel_rules_from_dict,
                load_channel_rules_from_profiles_dir,
                merge_channel_rules,
            )
            from .messengers.telegram import TelegramBotAdapter

            allowed_users = {
                u.strip()
                for u in os.environ.get("AUTOFIXER_TELEGRAM_ALLOWED_USERS", "").split(",")
                if u.strip()
            }
            if not allowed_users:
                raise ValueError("AUTOFIXER_TELEGRAM_ALLOWED_USERS must list at least one authorized user ID")
            allowed_chats_raw = os.environ.get("AUTOFIXER_TELEGRAM_ALLOWED_CHATS", "").strip()
            allowed_chats = (
                {c.strip() for c in allowed_chats_raw.split(",") if c.strip()}
                if allowed_chats_raw
                else None
            )
            contour_rules = (
                load_channel_rules_from_profiles_dir(args.profiles_dir)
                if getattr(args, "profiles_dir", None)
                else ()
            )
            extra_rules = (
                load_channel_rules_file(args.channels)
                if getattr(args, "channels", None)
                else load_channel_rules_from_dict(exec_cfg)
            )
            channel_rules = merge_channel_rules(extra_rules, contour_rules)
            matcher = (
                ChannelMatcher(channel_rules, router=optional_router, profiles={p.id: p for p in profiles})
                if channel_rules
                else None
            )
            gateway = MessengerGateway(
                service,
                allowed_user_ids=allowed_users,
                allowed_chat_ids=allowed_chats,
                channel_matcher=matcher,
            )
            bot = TelegramBotAdapter(gateway)
            if args.once:
                _, count = bot.poll_once(poll_timeout=min(args.poll_timeout, 5))
                print(json.dumps({"ok": True, "processed": count}))
                return 0
            bot.run_polling(poll_timeout=args.poll_timeout)
            return 0

        if args.command == "import-chat":
            from .messengers.backfill import import_telegram_export
            from .messengers.base import MessengerGateway
            from .messengers.channels import (
                ChannelMatcher,
                load_channel_rules_file,
                load_channel_rules_from_dict,
                load_channel_rules_from_profiles_dir,
                merge_channel_rules,
            )
            from .messengers.telegram import TelegramBotAdapter

            contour_rules = (
                load_channel_rules_from_profiles_dir(args.profiles_dir)
                if getattr(args, "profiles_dir", None)
                else ()
            )
            extra_rules = (
                load_channel_rules_file(args.channels)
                if getattr(args, "channels", None)
                else load_channel_rules_from_dict(exec_cfg)
            )
            channel_rules = merge_channel_rules(extra_rules, contour_rules)
            matcher = ChannelMatcher(channel_rules, router=optional_router, profiles={p.id: p for p in profiles})
            bot_for_reply = (
                TelegramBotAdapter(MessengerGateway(service, allowed_user_ids=set(), channel_matcher=matcher))
                if args.reply
                else None
            )
            res = import_telegram_export(
                export_path=args.file,
                service=service,
                matcher=matcher,
                channel_id=args.channel,
                chat_id_override=args.chat_id,
                since=args.since,
                limit=args.limit,
                apply=args.apply,
                reply=args.reply,
                bot_adapter=bot_for_reply,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "audit":
            if not profiles or poller is None:
                parser.error("provide --profile or --profiles-dir")
            if optional_router is None:
                parser.error("--models is required for audit")
            AuthorExecutor(optional_router.catalog.network).preflight()
            explorer = RepoExplorer(optional_router)
            auditor = TicketAuditor(optional_router)
            results: list[dict[str, Any]] = []
            for profile in profiles:
                adapter = unique_trackers[profile.tracker.board_id]
                pending_tasks = order_tasks_fresh_first(adapter.list_pending(), profile.backlog.stale_after_days)
                for candidate in pending_tasks[: max(1, args.limit)]:
                    hydrated = adapter.get_task(candidate.key)
                    report = auditor.audit_dry_run(profile, hydrated, run_id=str(uuid4()), explorer=explorer)
                    results.append(
                        {
                            "project_id": profile.id,
                            "task_key": hydrated.key,
                            "task_type": hydrated.task_type,
                            "created_at": hydrated.created_at,
                            "is_backlog": is_task_stale(hydrated, profile.backlog.stale_after_days),
                            **report.to_dict(),
                        }
                    )
            print(json.dumps({"ok": True, "dry_run": True, "audited": len(results), "results": results}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "sprint":
            if not profiles:
                parser.error("provide --profile or --profiles-dir")
            auth = AuthContext(actor="cli", scope="control" if args.action == "refill" else "read")
            if args.action == "status":
                res = service.get_sprint_status(auth, project_id=args.project)
            else:
                res = service.refill_sprint(auth, project_id=args.project, dry_run=(not args.apply))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "supervisor":
            if not profiles:
                parser.error("provide --profile or --profiles-dir")
            notify_fn = None
            notify_approval_fn = None
            notify_merge_fn = None
            bot_token = os.environ.get("AUTOFIXER_TELEGRAM_BOT_TOKEN", "").strip()
            allowed_raw = os.environ.get("AUTOFIXER_TELEGRAM_ALLOWED_USERS", "").strip()
            chat_ids = [x.strip() for x in allowed_raw.split(",") if x.strip()]
            if bot_token and chat_ids:
                from .messengers.base import MessengerGateway as _SupervisorGateway
                from .messengers.telegram import TelegramBotAdapter
                tg_client = TelegramBotAdapter(_SupervisorGateway(service, allowed_user_ids=set(chat_ids)))
                admin_chat = chat_ids[0]

                def _notify(msg: str) -> None:
                    tg_client.send_message(admin_chat, msg)

                def _notify_approval(ap_id: str, msg: str) -> None:
                    tg_client.send_message(
                        admin_chat,
                        msg,
                        reply_markup={
                            "inline_keyboard": [[
                                {"text": "✅ Одобрить", "callback_data": f"approve:{ap_id}"},
                                {"text": "❌ Отклонить", "callback_data": f"reject:{ap_id}"},
                            ]]
                        },
                    )

                def _notify_merge(run_id: str, msg: str) -> None:
                    tg_client.send_message(
                        admin_chat,
                        msg,
                        reply_markup={
                            "inline_keyboard": [[
                                {"text": "🔀 Смерджить PR", "callback_data": f"merge_ask:{run_id}"},
                            ]]
                        },
                    )

                notify_fn = _notify
                notify_approval_fn = _notify_approval
                notify_merge_fn = _notify_merge
            investigator = None
            if optional_router is not None:
                from .workflows.investigator import IncidentInvestigator, read_systemd_worker_log_tail

                self_prof = next((p for p in profiles if p.mode == "self_repair"), None)
                diag_tier = ""
                if self_prof is not None:
                    for cand in (self_prof.models.triage, self_prof.models.low):
                        if cand and cand in optional_router.catalog.tiers:
                            diag_tier = cand
                            break
                if not diag_tier and optional_router.catalog.tiers:
                    diag_tier = next(iter(optional_router.catalog.tiers))
                if diag_tier:
                    investigator = IncidentInvestigator(
                        optional_router,
                        tier_name=diag_tier,
                        log_reader=read_systemd_worker_log_tail,
                    )
            lease_probe = LocalLease(sdir / "leases") if lease_backend != "keeper" else None

            def _is_run_active(run_row: dict[str, Any]) -> bool:
                if lease_probe is None:
                    return False
                bid = str(run_row.get("board_id") or "").strip()
                tk = str(run_row.get("task_key") or "").strip()
                if not bid or not tk:
                    return False
                return lease_probe.is_held(f"{bid}:{tk}")

            sup = SupervisorEngine(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=profiles,
                trackers_by_board=unique_trackers,
                intake_handler=intake_handler,
                notify_fn=notify_fn,
                notify_approval_fn=notify_approval_fn,
                notify_merge_fn=notify_merge_fn,
                investigator=investigator,
                is_run_active_fn=_is_run_active if lease_probe is not None else None,
                hosting_factory=_hosting_factory,
            )
            res = sup.sweep(
                apply=bool(args.apply),
                stale_run_minutes=max(1, int(args.stale_minutes)),
                failure_threshold=max(1, int(args.failure_threshold)),
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        if sentry_hook is not None:
            sentry_hook.capture_exception(exc, tags={"command": args.command})
        raise
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
