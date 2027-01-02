"""Command-line entry point for autofixer (validate-profile, status, run, control, mcp)."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import tomllib
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from .control.health import ServiceHealthMonitor
from .control.http import ControlHttpServer
from .control.service import AuthContext, ControlService, TokenScope
from .core.budgets import BudgetManager, GlobalLimits, check_disk_space, is_task_stale, order_tasks_with_queue_controls
from .core.lease import LocalLease
from .core.models import ProjectProfile, Task, TrackerConfig
from .core.profiles import load_profile, load_profiles_dir, profile_json_schema
from .core.receipts import ReceiptStore
from .core.runtime_deploy import (
    deploy_runtime_update,
    finish_deferred_restart,
    get_runtime_deploy_status,
    load_runtime_deploy_config,
)
from .core.resilience import (
    clear_backoff_flag,
    is_backoff_active,
    read_backoff_flag,
)
from .core.security import redact_text
from .llm.executor import AuthorExecutor, ContainerLLMProvider, VpnPreflightError
from .llm.router import ModelCatalog, ModelRouter, TierSpec
from .observability.journal import EventJournal
from .observability.logging import configure_logging
from .observability.store import StateStore
from .runners.docker_runner import DockerCandidateRunner
from .trackers.base import LocalTracker, TrackerAdapter
from .trackers.forgejo_issues import ForgejoIssuesTracker
from .trackers.github_issues import GitHubIssuesTracker
from .trackers.outbox import flush_tracker_outbox, safe_post_comment, safe_transition
from .trackers.poller import MultiBoardPoller
from .trackers.vibe import VibeTracker
from .triage.classifier import TaskClassifier
from .vcs.hosting.bitbucket import BitbucketHostingProvider
from .vcs.hosting.forgejo import ForgejoHostingProvider
from .vcs.hosting.github import GitHubHostingProvider
from .vcs.publish import recover_interrupted_publications
from .workflows.engine import WorkflowEngine, WorkflowOutcome
from .workflows.supervisor import SupervisorEngine
from .workflows.self_repair import SelfRepairGuard
from .workflows.stages import cleanup_session_runtime_dirs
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


def _build_tracker(
    target: ProjectProfile | TrackerConfig,
    *,
    use_active_sprint: bool = False,
    store: StateStore | None = None,
    project_id: str = "",
) -> TrackerAdapter:
    if isinstance(target, ProjectProfile):
        cfg = target.tracker
        eff_sprint = target.sprint.use_active_sprint
        eff_pid = project_id or target.id
    else:
        cfg = target
        eff_sprint = use_active_sprint
        eff_pid = project_id
    t = cfg.type
    if t == "local":
        if store is None:
            raise ValueError("local tracker requires StateStore")
        return LocalTracker(cfg, store, project_id=eff_pid)
    if t == "vibe":
        return VibeTracker(cfg, use_active_sprint=eff_sprint)
    if t == "github":
        return GitHubIssuesTracker(cfg)
    if t == "forgejo":
        return ForgejoIssuesTracker(cfg)
    raise ValueError(f"unsupported live tracker type: {t!r}")


def _build_runner(profile: ProjectProfile):
    kind = profile.runner.kind
    if kind == "docker":
        return DockerCandidateRunner(timeout_s=profile.runner.timeout_s)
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
    store: StateStore | None = None,
):
    """Build a ControlService intake_handler that stores raw messages as tickets without rewriting."""
    del router
    by_id = {p.id: p for p in profiles}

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
        raw = (text or "").strip()
        if not raw:
            raise ValueError("intake text cannot be empty")
        profile = by_id.get(project_id)
        if profile is None:
            raise ValueError(f"unknown project_id for ticket creation: {project_id!r}")
        tracker = trackers_by_board.get(profile.tracker.board_id)
        if tracker is None:
            raise ValueError(f"tracker not configured for board: {profile.tracker.board_id!r}")
        first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
        raw_title = (first_line[:140] or "Новое обращение").strip()
        merged_labels = tuple(dict.fromkeys([*profile.tracker.labels, *labels]))
        eff_type = task_type or "Task"
        description = f"Source: `{source}` (`{actor}`)\n\n{raw}"
        if isinstance(tracker, VibeTracker):
            created = tracker.create_task(
                title=raw_title,
                description=description,
                labels=merged_labels,
                task_type=eff_type,
                idempotency_key=idempotency_key,
            )
        else:
            created = tracker.create_task(
                title=raw_title,
                description=description,
                labels=merged_labels,
                task_type=eff_type,
            )
        if store is not None and hasattr(store, "sync_external_task") and profile.tracker.type != "local":
            store.sync_external_task(
                profile.tracker.board_id,
                created.key,
                project_id=profile.id,
                title=created.title or raw_title,
                description=created.description or description,
                ticket_url=created.url,
                task_type=eff_type,
                labels=created.labels,
                sprint_id=created.sprint_id,
                team=created.team,
                assignee=created.assignee or profile.tracker.assignee,
                board_status=created.status or profile.tracker.todo,
                external_version=created.version,
                created_at=created.created_at,
            )
        return {
            "ticket_key": created.key,
            "project_id": profile.id,
            "ticket_url": created.url,
            "title": raw_title,
            "task_type": eff_type,
            "board_status": created.status or profile.tracker.todo,
        }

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


def _gc_stale_session_dirs(sessions_root: Path, store: StateStore, *, orphan_ttl_s: float = 7200.0) -> None:
    """Remove runtime workspace/gemini subdirs for terminal or orphaned session directories."""
    if not sessions_root.is_dir():
        return
    now = time.time()
    try:
        entries = list(sessions_root.iterdir())
    except OSError:
        return
    for item in entries:
        if not item.is_dir():
            continue
        sess = store.get_live_session(item.name)
        if sess is not None:
            if str(sess.get("status") or "") in ("completed", "closed", "failed"):
                cleanup_session_runtime_dirs(item)
            continue
        try:
            age = now - item.stat().st_mtime
        except OSError:
            continue
        if age >= orphan_ttl_s:
            cleanup_session_runtime_dirs(item)


def _apply_outcome_to_board(
    adapter: TrackerAdapter,
    profile: ProjectProfile,
    claimed: Any,
    outcome: WorkflowOutcome,
    *,
    store: StateStore | None = None,
) -> None:
    """Update internal_tasks stage and apply minimal external writes (ONLY PR link comment and DONE on merge)."""
    effective_task = outcome.final_task or claimed
    bid = str(getattr(effective_task, "board_id", "") or adapter.config.board_id)
    if outcome.status == "paused":
        return

    if outcome.status in ("deferred", "feature"):
        stage = "deferred"
    elif outcome.status in ("budget_exhausted", "deferred_infra"):
        stage = "ready"
    elif outcome.status in ("already_done", "obsolete", "merged", "done"):
        stage = "done"
    elif outcome.status == "awaiting_approval" or outcome.success:
        stage = "ready_to_merge"
    else:
        stage = "needs_attention"

    if store is not None and hasattr(store, "set_internal_task_stage"):
        store.set_internal_task_stage(
            bid,
            effective_task.key,
            stage,
            project_id=profile.id,
            title=getattr(effective_task, "title", None) or None,
        )

    if adapter.config.type == "local":
        return

    # Minimal external board contract: post ONLY PR link(s) when a PR was created, and transition ONLY to DONE when completed.
    pr_urls = outcome.pr_urls if isinstance(outcome.pr_urls, dict) else {}
    if pr_urls:
        pr_body = "PR:\n" + "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_urls.items()))
        c_idem = f"autofixer-{effective_task.key}-{effective_task.version}-pr-link"
        if store is not None:
            safe_post_comment(
                store,
                adapter,
                project_id=profile.id,
                board_id=bid,
                task_key=effective_task.key,
                body=pr_body,
                idempotency_key=c_idem,
            )
        else:
            adapter.post_comment(effective_task.key, pr_body, idempotency_key=c_idem)

    if stage == "done":
        if hasattr(adapter, "resolve_column_for_stage"):
            done_col = adapter.resolve_column_for_stage("done", team=getattr(effective_task, "team", ""))
        else:
            done_col = adapter.config.done
        if done_col and done_col != getattr(effective_task, "status", ""):
            t_idem = f"autofixer-{effective_task.key}-{effective_task.version}-done"
            if store is not None:
                moved = safe_transition(
                    store,
                    adapter,
                    project_id=profile.id,
                    board_id=bid,
                    task=effective_task,
                    task_key=effective_task.key,
                    target_column=done_col,
                    idempotency_key=t_idem,
                )
                if moved and hasattr(store, "sync_task_board_state"):
                    store.sync_task_board_state(
                        profile.id,
                        effective_task.key,
                        board_status=done_col,
                        sprint_id=str(getattr(effective_task, "sprint_id", "") or ""),
                    )
            else:
                adapter.transition(effective_task, done_col, idempotency_key=t_idem)


def _classify_shared_board_candidate(
    classifier: TaskClassifier,
    candidate: Any,
    board_profiles: list[ProjectProfile],
    *,
    journal: EventJournal,
    board_id: str,
) -> Any | None:
    """Classify an unbound shared-board task without crashing the worker cycle on transient provider errors."""
    run_id = str(uuid4())
    try:
        return classifier.classify(candidate, board_profiles, run_id=run_id)
    except Exception as exc:
        err_msg = redact_text(f"{type(exc).__name__}: {exc}")[:400]
        try:
            journal.emit(
                run_id,
                "classify",
                "rejected",
                {"board_id": board_id, "error": err_msg},
                project_id=board_profiles[0].id if board_profiles else "",
                run_id=run_id,
                task_key=str(getattr(candidate, "key", "")),
                task_version=int(getattr(candidate, "version", 1) or 1),
            )
        except Exception:
            pass
        print(
            f"[autofixer] classifier failed for {board_id}/{getattr(candidate, 'key', '?')}: {err_msg}",
            file=sys.stderr,
        )
        return None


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
        for tcfg in p.all_trackers:
            by_board.setdefault(tcfg.board_id, [])
            if p not in by_board[tcfg.board_id]:
                by_board[tcfg.board_id].append(p)

    pending = poller.poll_once()
    summary: dict[str, Any] = {"boards": {}, "processed": []}
    summary["outbox"] = flush_tracker_outbox(
        store,
        poller.adapters,
        healthy_boards=set(pending.keys()),
        journal=journal,
    )

    runnable_by_board: dict[str, list[Task]] = {}
    for bid, tasks in pending.items():
        board_profiles = by_board[bid]
        single_pid = board_profiles[0].id if len(board_profiles) == 1 else ""
        polled_by_key: dict[str, Task] = {t.key: t for t in tasks}
        for t in tasks:
            store.sync_external_task(
                bid,
                t.key,
                project_id=single_pid,
                title=t.title,
                description=t.description,
                ticket_url=t.url,
                task_type=t.task_type,
                labels=t.labels,
                sprint_id=t.sprint_id,
                team=t.team,
                assignee=t.assignee,
                board_status=t.status,
                external_version=t.version,
                created_at=t.created_at,
            )
        runnable_rows = store.list_internal_tasks(board_id=bid, stages=("unlabeled", "ready"))
        board_runnable: list[Task] = []
        for r in runnable_rows:
            tk = str(r["task_key"])
            fresh_t = polled_by_key.get(tk)
            if fresh_t is not None:
                board_runnable.append(fresh_t)
            else:
                board_runnable.append(
                    Task(
                        board_id=bid,
                        key=tk,
                        version=int(r.get("external_version") or 1),
                        title=str(r.get("title") or ""),
                        description=str(r.get("description") or ""),
                        status=str(r.get("board_status") or "TODO"),
                        labels=tuple(r.get("labels") or ()),
                        task_type=str(r.get("task_type") or "Bug"),
                        assignee=str(r.get("assignee") or ""),
                        url=str(r.get("ticket_url") or ""),
                        created_at=str(r.get("created_at") or ""),
                        updated_at=str(r.get("updated_at") or ""),
                        sprint_id=str(r.get("sprint_id") or ""),
                        team=str(r.get("team") or ""),
                    )
                )
        runnable_by_board[bid] = board_runnable
        store.replace_board_queue_items(
            bid,
            [
                {
                    "task_key": t.key,
                    "title": t.title,
                    "status": t.status,
                    "ticket_url": t.url,
                    "task_type": t.task_type,
                    "sprint_id": t.sprint_id,
                    "created_at": t.created_at,
                    "board_position": idx,
                }
                for idx, t in enumerate(board_runnable)
            ],
        )
        for p in board_profiles:
            for t in tasks:
                store.sync_task_board_state(
                    p.id,
                    t.key,
                    board_status=t.status,
                    task_title=t.title,
                    ticket_url=t.url,
                    sprint_id=t.sprint_id,
                )
        summary["boards"][bid] = {
            "projects": [p.id for p in board_profiles],
            "pending": len(board_runnable),
            "keys": [t.key for t in board_runnable],
        }
        for bp in board_profiles:
            store.record_board_poll(
                bp.id,
                board_id=bid,
                pending=len(board_runnable),
                keys=[t.key for t in board_runnable[:20]],
            )

    # Sync live tracker board_status + titles for non-running tracked tasks (batched & 5-min throttled across processes)
    now_ts = time.time()
    last_sync_raw = store.get_flag("sync:board_state:last_ts") or "0"
    try:
        last_sync_ts = float(last_sync_raw)
    except ValueError:
        last_sync_ts = 0.0
    if now_ts - last_sync_ts >= 300.0 and pending:
        store.set_flag("sync:board_state:last_ts", str(int(now_ts)))
        profiles_by_id = {p.id: p for p in profiles}
        sync_targets = list(dict.fromkeys(store.list_tasks_for_board_sync(limit=40) + store.list_tasks_missing_title(limit=20)))
        grouped_by_board: dict[str, list[tuple[str, str]]] = {}
        for pid, tk in sync_targets[:50]:
            prof = profiles_by_id.get(pid)
            if prof is None or prof.tracker.board_id not in pending:
                continue
            grouped_by_board.setdefault(prof.tracker.board_id, []).append((pid, tk))
        for bid, pairs in grouped_by_board.items():
            sync_adapter = poller.adapters.get(bid)
            if sync_adapter is None:
                continue
            batch_fn = getattr(sync_adapter, "get_tasks_batch", None)
            if callable(batch_fn):
                try:
                    batch_map = batch_fn([tk for _, tk in pairs])
                    for pid, tk in pairs:
                        task_obj = batch_map.get(tk)
                        if task_obj is not None:
                            store.sync_external_task(
                                bid,
                                tk,
                                project_id=pid,
                                title=task_obj.title,
                                description=task_obj.description,
                                ticket_url=task_obj.url,
                                task_type=task_obj.task_type,
                                labels=task_obj.labels,
                                sprint_id=task_obj.sprint_id,
                                team=task_obj.team,
                                assignee=task_obj.assignee,
                                board_status=task_obj.status,
                                external_version=task_obj.version,
                                created_at=task_obj.created_at,
                            )
                            store.sync_task_board_state(
                                pid,
                                tk,
                                board_status=task_obj.status,
                                task_title=task_obj.title,
                                ticket_url=task_obj.url,
                                sprint_id=task_obj.sprint_id,
                            )
                except Exception:
                    continue
            else:
                for pid, tk in pairs:
                    try:
                        task_obj = sync_adapter.get_task(tk)
                        store.sync_external_task(
                            bid,
                            tk,
                            project_id=pid,
                            title=task_obj.title,
                            description=task_obj.description,
                            ticket_url=task_obj.url,
                            task_type=task_obj.task_type,
                            labels=task_obj.labels,
                            sprint_id=task_obj.sprint_id,
                            team=task_obj.team,
                            assignee=task_obj.assignee,
                            board_status=task_obj.status,
                            external_version=task_obj.version,
                            created_at=task_obj.created_at,
                        )
                        store.sync_task_board_state(
                            pid,
                            tk,
                            board_status=task_obj.status,
                            task_title=task_obj.title,
                            ticket_url=task_obj.url,
                            sprint_id=task_obj.sprint_id,
                        )
                    except Exception:
                        continue
        # Sync active + closed sprint metadata once per healthy sprint-enabled board (throttled to 5 min)
        for bid in pending:
            sp_adapter = poller.adapters.get(bid)
            if sp_adapter is None or not getattr(sp_adapter.capabilities, "supports_sprints", False):
                continue
            list_sp_fn = getattr(sp_adapter, "list_sprints", None)
            if callable(list_sp_fn):
                try:
                    sprints = list_sp_fn(statuses=("active", "closed"), limit=20)
                    store.upsert_board_sprints(bid, sprints)
                except Exception:
                    continue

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
    try:
        executor.preflight()
    except VpnPreflightError as exc:
        err_txt = redact_text(str(exc))[:240]
        summary["vpn_unavailable"] = err_txt
        if store.get_flag("outage_alert:vpn") is None:
            store.set_flag("outage_alert:vpn", err_txt)
            journal.emit(
                str(uuid4()),
                "vpn_preflight",
                "deferred",
                {"error": err_txt},
                project_id="system",
            )
        return summary
    if store.get_flag("outage_alert:vpn") is not None:
        store.delete_flag("outage_alert:vpn")

    if is_backoff_active(store, "infra_backoff:llm"):
        summary["llm_backoff"] = read_backoff_flag(store, "infra_backoff:llm")
        return summary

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
    guard = SelfRepairGuard()
    _gc_stale_session_dirs(state_dir / "sessions", store)
    pub_recoveries = recover_interrupted_publications(
        profiles,
        state_dir,
        lease_factory=poller.lease_factory,
        journal=journal,
    )
    if pub_recoveries:
        summary["publication_recoveries"] = pub_recoveries

    disk_status = check_disk_space(state_dir)
    if not disk_status["ok"]:
        summary["disk_low"] = disk_status
        return summary

    # Prioritize operator-requested resumes of paused interactive sessions ahead of new TO DO claims.
    for sess in store.list_live_sessions(status="resume_requested", limit=10):
        s_prof = next((p for p in profiles if p.id == sess.get("project_id")), None)
        if s_prof is None or budgets.is_paused(s_prof.id):
            continue
        s_bid = s_prof.tracker.board_id
        s_adapter = poller.adapters.get(s_bid)
        if s_adapter is None:
            continue
        s_key = str(sess.get("task_key") or "")
        if not s_key:
            continue
        lease = poller.lease_factory() if poller.lease_factory else None
        lease_key = f"{s_bid}:{s_key}"
        token = str(uuid4())
        try:
            if lease is not None:
                lease.acquire(lease_key, token)
            resumed_task = s_adapter.get_task(s_key)
        except Exception:
            if lease is not None:
                lease.close()
            continue
        try:
            receipt_store = ReceiptStore(state_dir / "receipts" / f"{s_prof.id}.json")
            engine = WorkflowEngine(
                router=router,
                runner=_build_runner(s_prof),
                store=store,
                journal=journal,
                budgets=budgets,
                hosting_factory=_hosting_factory,
                self_repair_guard=guard,
                sessions_dir=state_dir / "sessions",
            )

            def _check_resume_owned(_lease: Any = lease, _key: str = lease_key) -> bool:
                return _lease.owned(_key) if _lease is not None else True

            outcome = engine.resume_session(
                s_prof,
                resumed_task,
                sess,
                receipt_store=receipt_store,
                can_publish=_check_resume_owned,
            )
            _apply_outcome_to_board(s_adapter, s_prof, resumed_task, outcome, store=store)
            summary["processed"].append(
                {
                    "project_id": s_prof.id,
                    "task_key": s_key,
                    "status": outcome.status,
                    "branch": outcome.branch,
                    "resumed": True,
                }
            )
            return summary
        finally:
            if lease is not None:
                lease.close()

    waiting_deps = store.list_dependencies(status="waiting")
    blocked_by_board: dict[str, set[str]] = {}
    dep_pairs_by_board: dict[str, list[tuple[str, str]]] = {}
    for dep in waiting_deps:
        dbid = str(dep.get("board_id") or "")
        bkey = str(dep.get("blocked_key") or "")
        blkr = str(dep.get("blocker_key") or "")
        if dbid and bkey:
            blocked_by_board.setdefault(dbid, set()).add(bkey)
            if blkr and ":" not in blkr:
                dep_pairs_by_board.setdefault(dbid, []).append((blkr, bkey))

    # Prioritize self_repair boards strictly ahead of standard project boards.
    ordered_boards = sorted(
        runnable_by_board.items(),
        key=lambda item: (0 if any(p.mode == "self_repair" for p in by_board[item[0]]) else 1, item[0]),
    )
    for bid, tasks in ordered_boards:
        board_profiles = by_board[bid]
        if not tasks or all(
            budgets.is_paused(p.id) or not budgets.has_daily_headroom(p.id, p.budgets)
            for p in board_profiles
        ):
            continue
        adapter = poller.adapters[bid]
        stale_days = min(p.backlog.stale_after_days for p in board_profiles)
        board_controls = store.get_queue_controls_for_board(bid)
        ordered_tasks = order_tasks_with_queue_controls(
            tasks,
            stale_days,
            board_controls,
            blocked_keys=blocked_by_board.get(bid),
            blocker_pairs=dep_pairs_by_board.get(bid),
        )
        for candidate in ordered_tasks:
            if any(store.has_active_live_session(p.id, candidate.key) for p in board_profiles):
                continue
            if candidate.task_type in board_profiles[0].backlog.skip_task_types:
                continue
            it_row = store.get_internal_task(bid, candidate.key) if hasattr(store, "get_internal_task") else None
            stored_wt = str(it_row.get("work_type") or "").strip().lower() if it_row else ""
            work_type = (
                stored_wt
                if stored_wt in ("bug", "feature", "chore", "research", "needs_info", "manual")
                else "bug"
            )
            complexity = "low"
            if len(board_profiles) == 1:
                profile = board_profiles[0]
            else:
                bound_pid = (str(it_row.get("project_id") or "") if it_row else "") or (
                    store.get_bound_project_for_task(candidate.key) if hasattr(store, "get_bound_project_for_task") else ""
                )
                bound_prof = next((p for p in board_profiles if p.id == bound_pid), None) if bound_pid else None
                if bound_prof is not None:
                    profile = bound_prof
                else:
                    skip_flag_key = f"classifier_skip:{bid}:{candidate.key}"
                    cached_skip = store.get_flag(skip_flag_key) or ""
                    if cached_skip.startswith(f"{candidate.version}:"):
                        continue
                    decision = _classify_shared_board_candidate(
                        classifier,
                        candidate,
                        board_profiles,
                        journal=journal,
                        board_id=bid,
                    )
                    if decision is None:
                        continue
                    if decision.skip:
                        store.set_flag(skip_flag_key, f"{candidate.version}:{(decision.rationale or 'skipped')[:160]}")
                        fallback_profs = sorted(
                            board_profiles,
                            key=lambda p: (1 if p.mode == "self_repair" else 0, -len(p.repos), p.id),
                        )
                        skip_pid = decision.project_id or fallback_profs[0].id
                        skip_wt = (
                            decision.work_type
                            if decision.work_type in ("research", "manual", "chore", "feature")
                            else "manual"
                        )
                        store.set_internal_task_stage(
                            bid,
                            candidate.key,
                            "deferred",
                            project_id=skip_pid,
                            work_type=skip_wt,
                        )
                        continue
                    if not decision.project_id:
                        continue
                    matched_profile = next((p for p in board_profiles if p.id == decision.project_id), None)
                    if matched_profile is None:
                        continue
                    profile = matched_profile
                    work_type = decision.work_type
                    complexity = decision.complexity

            if budgets.is_paused(profile.id) or not budgets.has_daily_headroom(profile.id, profile.budgets):
                continue
            if is_backoff_active(store, f"infra_backoff:{profile.id}:{candidate.key}"):
                continue
            if candidate.task_type in profile.backlog.skip_task_types:
                continue
            is_stale = is_task_stale(candidate, profile.backlog.stale_after_days)
            receipt_store = ReceiptStore(state_dir / "receipts" / f"{profile.id}.json")
            if receipt_store.is_quarantined(candidate.key):
                continue
            rework_flag_key = f"rework_after_merge:{bid}:{candidate.key}"
            is_post_merge_rework = store.get_flag(rework_flag_key) is not None
            claimed_tuple = poller.claim_with_lease(
                bid,
                candidate,
                allow_closed_rework=is_post_merge_rework,
            )
            if claimed_tuple is None:
                continue
            claimed, lease, _ = claimed_tuple
            started_as_ready = bool(it_row and str(it_row.get("stage") or "") == "ready")
            if is_post_merge_rework:
                store.delete_flag(rework_flag_key)
            store.set_internal_task_stage(
                bid,
                claimed.key,
                "in_progress",
                project_id=profile.id,
                title=claimed.title or None,
                description=claimed.description or None,
            )
            try:
                def _worker_merge_post_hook(
                    project_id: str, task_key: str, pr_urls: dict[str, str], actor: str
                ) -> dict[str, Any]:
                    unblocked: list[str] = []
                    for dep in store.list_dependencies(status="waiting"):
                        if dep.get("blocker_key") != task_key and dep.get("blocker_key") != f"self_repair:{project_id}:{task_key}":
                            continue
                        b_prof = next((p for p in profiles if p.id == dep["project_id"]), None)
                        b_adapter = poller.adapters.get(dep["board_id"])
                        if b_prof is not None and b_adapter is not None:
                            try:
                                b_task = b_adapter.get_task(dep["blocked_key"])
                                safe_transition(
                                    store,
                                    b_adapter,
                                    project_id=b_prof.id,
                                    board_id=b_prof.tracker.board_id,
                                    task=b_task,
                                    task_key=dep["blocked_key"],
                                    target_column=b_prof.tracker.todo,
                                    idempotency_key=f"automerge-unblock-{dep['dep_id']}",
                                )
                            except Exception:
                                pass
                        store.mark_dependency_unblocked(dep["dep_id"])
                        unblocked.append(str(dep["blocked_key"]))
                    return {"unblocked": unblocked, "actor": actor, "pr_count": len(pr_urls)}

                engine = WorkflowEngine(
                    router=router,
                    runner=_build_runner(profile),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    hosting_factory=_hosting_factory,
                    self_repair_guard=guard,
                    merge_post_hook=_worker_merge_post_hook,
                )
                lease_key = f"{bid}:{claimed.key}"

                def _check_owned(_lease: Any = lease, _key: str = lease_key) -> bool:
                    return _lease.owned(_key) if _lease is not None else True

                outcome = engine.execute(
                    profile,
                    claimed,
                    work_type=work_type,  # type: ignore[arg-type]
                    complexity=complexity,  # type: ignore[arg-type]
                    receipt_store=receipt_store,
                    can_publish=_check_owned,
                    is_backlog=is_stale,
                    tracker=adapter,
                    started_as_ready=started_as_ready,
                )
                if outcome.status != "deferred_infra":
                    clear_backoff_flag(store, f"infra_backoff:{profile.id}:{claimed.key}")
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
    p_imp.add_argument("--index-only", action="store_true", help="Only index messages into chat_messages without creating tickets/ideas")
    p_imp.add_argument("--reply", action="store_true", help="Opt-in: post reply messages in Telegram for created items")
    p_imp.add_argument("--state-dir", type=Path)
    p_imp.add_argument("--execution", type=Path)

    p_tgmcp = sub.add_parser("telegram-mcp", help="Run strictly read-only Telegram MTProto Streamable HTTP MCP server")
    p_tgmcp.add_argument("--config", type=Path, required=True, help="External telegram-mcp.toml config path")

    p_tglogin = sub.add_parser("telegram-mcp-login", help="One-time interactive MTProto sign-in for telegram-mcp")
    p_tglogin.add_argument("--config", type=Path, required=True, help="External telegram-mcp.toml config path")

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

    p_dep = sub.add_parser("deploy-runtime", help="Update dedicated clean runtime checkout from origin/main with smoke check and rollback")
    p_dep.add_argument("--execution", type=Path)
    p_dep.add_argument("--profile", type=Path)
    p_dep.add_argument("--profiles-dir", type=Path)
    p_dep.add_argument("--state-dir", type=Path)
    p_dep.add_argument("--dry-run", action="store_true", help="Fetch and report update readiness without mutating runtime or restarting services")
    p_dep.add_argument("--finish-restart", action="store_true", help=argparse.SUPPRESS)
    p_dep.add_argument("--previous-sha", default="", help=argparse.SUPPRESS)

    p_rev = sub.add_parser("revoke-sessions", help="Revoke persistent Telegram Mini App web sessions in SQLite")
    p_rev.add_argument("--execution", type=Path)
    p_rev.add_argument("--state-dir", type=Path)
    p_rev.add_argument("--user-id", default="", help="Optional Telegram user ID to revoke (default: revoke all)")
    p_dep.add_argument("--target-sha", default="", help=argparse.SUPPRESS)

    p_dt = sub.add_parser("dialog-tracker", help="Read/update the project tracker via Autofixer Control API from an interactive dialog")
    p_dt.add_argument("action", choices=("show", "list", "comment", "update", "create"))
    p_dt.add_argument("--url", default="", help="Control API base URL (defaults to AUTOFIXER_URL or http://127.0.0.1:8420)")
    p_dt.add_argument("--project", default="", help="Project ID (defaults to AUTOFIXER_PROJECT_ID)")
    p_dt.add_argument("--task", default="", help="Task key (defaults to AUTOFIXER_TASK_KEY)")
    p_dt.add_argument("--query", default="", help="Optional filter for list")
    p_dt.add_argument("--limit", type=int, default=30)
    p_dt.add_argument("--text", default="", help="Comment text (for comment)")
    p_dt.add_argument("--title", default="", help="Ticket title (for create)")
    p_dt.add_argument("--description", default=None, help="Full description (for create or replace in update)")
    p_dt.add_argument("--append-description", default=None, help="Append markdown section to description (for update)")
    p_dt.add_argument("--column", default="", help="Target board column (for update)")
    p_dt.add_argument("--requeue", action="store_true", help="Release quarantine and move task back to TODO (for update)")
    p_dt.add_argument("--type", dest="task_type", default="Task", help="Ticket type (for create)")
    p_dt.add_argument("--label", action="append", default=[], help="Optional ticket label (repeatable, for create)")

    args = parser.parse_args(argv)
    configure_logging(os.environ.get("AUTOFIXER_LOG_LEVEL", "INFO"))

    if args.command == "dialog-tracker":
        return _run_dialog_tracker_cli(args)

    if args.command == "telegram-mcp-login":
        from .messengers.telegram_mcp import load_telegram_mcp_config, run_interactive_telegram_login

        cfg = load_telegram_mcp_config(args.config)
        session_path = run_interactive_telegram_login(cfg)
        print(json.dumps({"ok": True, "session_path": str(session_path)}, ensure_ascii=False))
        return 0

    if args.command == "telegram-mcp":
        from .messengers.telegram_mcp import (
            TelegramMcpService,
            TelethonReaderBackend,
            create_telegram_mcp_http_server,
            load_telegram_mcp_config,
        )

        cfg = load_telegram_mcp_config(args.config)
        bearer_token = os.environ.get(cfg.token_env, "").strip()
        if not bearer_token:
            parser.error(f"missing bearer token env var: {cfg.token_env}")
        api_id_raw = os.environ.get(cfg.api_id_env, "").strip()
        api_hash = os.environ.get(cfg.api_hash_env, "").strip()
        if not api_id_raw or not api_hash:
            parser.error(f"missing Telegram API credentials env vars: {cfg.api_id_env}, {cfg.api_hash_env}")
        backend = TelethonReaderBackend(
            api_id=int(api_id_raw),
            api_hash=api_hash,
            session_path=cfg.session_path,
        )
        mcp_svc = TelegramMcpService(cfg.allowed_chats, backend)
        httpd = create_telegram_mcp_http_server(
            mcp_svc,
            host=cfg.host,
            port=cfg.port,
            bearer_token=bearer_token,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "service": "autofixer-telegram-mcp",
                    "url": f"http://{cfg.host}:{cfg.port}/mcp",
                    "allowed_chats": [c.chat_id for c in cfg.allowed_chats],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
            backend.close()
        return 0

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

    if args.command == "revoke-sessions":
        sdir = _state_dir(args, exec_cfg)
        store = StateStore(sdir / "state.db")
        try:
            target_uid = str(getattr(args, "user_id", "") or "").strip() or None
            revoked_count = store.revoke_web_sessions(user_id=target_uid, now_ts=time.time())
        finally:
            store.close()
        print(
            json.dumps(
                {
                    "ok": True,
                    "revoked_count": revoked_count,
                    "user_id": target_uid or "",
                    "state_db": str(sdir / "state.db"),
                },
                ensure_ascii=False,
            )
        )
        return 0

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

    def make_lease():
        return LocalLease(sdir / "leases")

    # Deduplicate trackers by board_id across all boards of every profile so shared boards are polled once
    unique_trackers: dict[str, TrackerAdapter] = {}
    for p in profiles:
        for tcfg in p.all_trackers:
            if tcfg.board_id not in unique_trackers:
                unique_trackers[tcfg.board_id] = _build_tracker(
                    tcfg,
                    use_active_sprint=p.sprint.use_active_sprint,
                    store=store,
                    project_id=p.id,
                )
    poller = MultiBoardPoller(list(unique_trackers.values()), lease_factory=make_lease) if unique_trackers else None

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

    optional_router = _build_optional_router(getattr(args, "models", None), budgets)
    intake_handler = (
        make_intake_handler(profiles, unique_trackers, router=optional_router, store=store)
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
        del kind
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"resumed": False, "reason": f"unknown project {project_id}"}
        it_row = store.find_internal_task_by_key(task_key, project_id=project_id)
        bid = str(it_row["board_id"]) if it_row else prof.tracker.board_id
        store.set_internal_task_stage(bid, task_key, "ready", project_id=project_id)
        return {
            "resumed": True,
            "queued": False,
            "task_key": task_key,
            "moved_to": "ready",
        }

    deploy_cfg = load_runtime_deploy_config(exec_cfg)
    sr_forbidden_roots = tuple(
        r.path.resolve() for p in profiles if p.mode == "self_repair" for r in p.repos.values()
    )
    exec_path_resolved = getattr(args, "execution", None)
    profiles_dir_resolved = getattr(args, "profiles_dir", None)

    def _runtime_deploy_status() -> dict[str, Any]:
        return get_runtime_deploy_status(deploy_cfg, store)

    def _runtime_deploy_call(
        *,
        dry_run: bool = False,
        actor: str = "system",
        trigger: str = "manual",
        caller_unit: str = "",
    ) -> dict[str, Any]:
        res = deploy_runtime_update(
            deploy_cfg,
            store=store,
            journal=journal,
            state_dir=sdir,
            execution_path=exec_path_resolved,
            profiles_dir=profiles_dir_resolved,
            forbidden_roots=sr_forbidden_roots,
            dry_run=dry_run,
            actor=actor,
            trigger=trigger,
            caller_unit=caller_unit,
        )
        return res.to_dict()

    def merge_post_hook(project_id: str, task_key: str, pr_urls: dict[str, str], actor: str) -> dict[str, Any]:
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"commented": False, "unblocked": []}
        it_row = store.find_internal_task_by_key(task_key, project_id=project_id)
        bid = str(it_row["board_id"]) if it_row else prof.tracker.board_id
        adapter = unique_trackers.get(bid) or unique_trackers.get(prof.tracker.board_id)
        commented = False
        unblocked: list[str] = []
        runtime_deploy_res: dict[str, Any] | None = None
        store.set_internal_task_stage(bid, task_key, "done", project_id=project_id, board_status=prof.tracker.done)
        if adapter is not None and adapter.config.type != "local":
            if pr_urls:
                pr_body = "PR:\n" + "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_urls.items()))
                commented = safe_post_comment(
                    store,
                    adapter,
                    project_id=project_id,
                    board_id=bid,
                    task_key=task_key,
                    body=pr_body,
                    idempotency_key=f"autofixer-{task_key}-merged-{actor}",
                )
            done_col = (
                adapter.resolve_column_for_stage("done")
                if hasattr(adapter, "resolve_column_for_stage")
                else adapter.config.done
            ) or adapter.config.done
            if done_col:
                moved_done = safe_transition(
                    store,
                    adapter,
                    project_id=project_id,
                    board_id=bid,
                    task=None,
                    task_key=task_key,
                    target_column=done_col,
                    idempotency_key=f"autofixer-{task_key}-merged-done-{actor}",
                )
                if moved_done and hasattr(store, "sync_task_board_state"):
                    store.sync_task_board_state(project_id, task_key, board_status=done_col)
        for dep in store.list_dependencies(status="waiting", project_id=project_id):
            if str(dep.get("blocker_key") or "") != task_key:
                continue
            blocked_key = str(dep["blocked_key"])
            dep_bid = str(dep.get("board_id") or bid)
            store.set_internal_task_stage(dep_bid, blocked_key, "ready", project_id=project_id)
            store.mark_dependency_unblocked(str(dep["dep_id"]))
            unblocked.append(blocked_key)
        # For self_repair merges, deploy the clean runtime checkout BEFORE unblocking dependent tasks.
        can_unblock_sr = True
        if prof.mode == "self_repair" and deploy_cfg.enabled:
            runtime_deploy_res = _runtime_deploy_call(
                dry_run=False,
                actor=actor,
                trigger="merge_post_hook",
                caller_unit=deploy_cfg.self_service,
            )
            can_unblock_sr = bool(runtime_deploy_res.get("ok"))
        # Also unblock cross-project/cross-board tasks waiting on this self-repair ticket.
        sr_blocker_key = f"self_repair:{project_id}:{task_key}"
        profiles_by_id = {p.id: p for p in profiles}
        if can_unblock_sr:
            for dep in store.list_dependencies(status="waiting"):
                if str(dep.get("reason") or "") != "self_repair_needed":
                    continue
                if str(dep.get("blocker_key") or "") != sr_blocker_key:
                    continue
                dep_pid = str(dep.get("project_id") or "")
                dep_prof = profiles_by_id.get(dep_pid)
                if dep_prof is None:
                    continue
                blocked_key = str(dep["blocked_key"])
                dep_bid = str(dep.get("board_id") or dep_prof.tracker.board_id)
                store.set_internal_task_stage(dep_bid, blocked_key, "ready", project_id=dep_pid)
                store.mark_dependency_unblocked(str(dep["dep_id"]))
                unblocked.append(blocked_key)
        out: dict[str, Any] = {"commented": commented, "unblocked": unblocked}
        if runtime_deploy_res is not None:
            out["runtime_deploy"] = runtime_deploy_res
        return out

    receipt_stores = {p.id: ReceiptStore(sdir / "receipts" / f"{p.id}.json") for p in profiles}
    def task_sync_handler(project_id: str, task_key: str) -> dict[str, Any]:
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"synced": False, "reason": f"unknown project {project_id}"}
        it_row = store.find_internal_task_by_key(task_key, project_id=project_id)
        bid = str(it_row["board_id"]) if it_row else prof.tracker.board_id
        adapter = unique_trackers.get(bid) or unique_trackers.get(prof.tracker.board_id)
        if adapter is None:
            return {"synced": False, "reason": "tracker not available"}
        task_obj = adapter.get_task(task_key)
        store.sync_external_task(
            bid,
            task_key,
            project_id=project_id,
            title=task_obj.title,
            ticket_url=task_obj.url,
            task_type=task_obj.task_type,
            labels=task_obj.labels,
            sprint_id=task_obj.sprint_id,
            team=task_obj.team,
            assignee=task_obj.assignee,
            board_status=task_obj.status,
            external_version=task_obj.version,
            created_at=task_obj.created_at,
        )
        store.sync_task_board_state(
            project_id,
            task_key,
            board_status=task_obj.status,
            task_title=task_obj.title,
            ticket_url=task_obj.url,
            sprint_id=task_obj.sprint_id,
        )
        return {"synced": True, "board_status": task_obj.status, "task_title": task_obj.title}

    def task_comment_handler(project_id: str, task_key: str, text: str, requeue: bool) -> dict[str, Any]:
        del text
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return {"commented": False, "requeued": False, "reason": f"unknown project {project_id}"}
        it_row = store.find_internal_task_by_key(task_key, project_id=project_id)
        bid = str(it_row["board_id"]) if it_row else prof.tracker.board_id
        if requeue:
            store.set_internal_task_stage(bid, task_key, "ready", project_id=project_id)
            return {"commented": False, "requeued": True, "queued": False, "board_status": "В очереди"}
        return {"commented": False, "requeued": False, "queued": False, "board_status": ""}

    def tracker_lookup(project_id: str) -> Any:
        if project_id in unique_trackers:
            return unique_trackers[project_id]
        prof = {p.id: p for p in profiles}.get(project_id)
        if prof is None:
            return None
        return unique_trackers.get(prof.tracker.board_id)

    proxy_url = ""
    if optional_router is not None:
        net = optional_router.catalog.network
        if net.mode == "proxy" and net.proxy_url:
            proxy_url = net.proxy_url
    health_monitor = (
        ServiceHealthMonitor(
            profiles,
            proxy_url=proxy_url,
            state_dir=sdir,
        )
        if profiles
        else None
    )

    lease_probe_ctl = LocalLease(sdir / "leases")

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
        task_sync_handler=task_sync_handler,
        task_comment_handler=task_comment_handler,
        tracker_lookup=tracker_lookup,
        health_monitor=health_monitor,
        router=optional_router,
        runtime_deploy_handler=(
            lambda dry_run, actor: _runtime_deploy_call(
                dry_run=dry_run,
                actor=actor,
                trigger="control_api",
                caller_unit=deploy_cfg.self_service,
            )
        )
        if deploy_cfg.enabled
        else None,
        runtime_deploy_status_handler=_runtime_deploy_status,
        is_lease_held_fn=lambda bid, tk: lease_probe_ctl.is_held(f"{bid}:{tk}"),
    )

    try:
        if args.command == "deploy-runtime":
            if getattr(args, "finish_restart", False):
                res = finish_deferred_restart(
                    deploy_cfg,
                    store=store,
                    journal=journal,
                    state_dir=sdir,
                    previous_sha=str(args.previous_sha or "").strip(),
                    target_sha=str(args.target_sha or "").strip(),
                )
            else:
                res = deploy_runtime_update(
                    deploy_cfg,
                    store=store,
                    journal=journal,
                    state_dir=sdir,
                    execution_path=exec_path_resolved,
                    profiles_dir=profiles_dir_resolved,
                    forbidden_roots=sr_forbidden_roots,
                    dry_run=bool(args.dry_run),
                    actor="cli",
                    trigger="cli",
                )
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
            return 0 if res.ok else 1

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
                            print(f"[autofixer] control_poller error: {redact_text(str(exc))[:240]}", file=sys.stderr)
                        time.sleep(max(10, args.poll_interval))

                threading.Thread(target=_bg_poll, daemon=True).start()
            import threading as _bg_threading

            def _bg_dialog_meter() -> None:
                meter_auth = AuthContext(actor="dialog-meter", scope="control")
                while True:
                    try:
                        service.sync_active_dialog_sessions(meter_auth)
                    except Exception:
                        pass
                    time.sleep(15)

            _bg_threading.Thread(target=_bg_dialog_meter, daemon=True).start()
            if health_monitor is not None:
                def _bg_health() -> None:
                    while True:
                        try:
                            health_monitor.refresh()
                        except Exception:
                            pass
                        time.sleep(60)

                _bg_threading.Thread(target=_bg_health, daemon=True).start()
            tg_allowed = {
                u.strip()
                for u in os.environ.get("AUTOFIXER_TELEGRAM_ALLOWED_USERS", "").split(",")
                if u.strip()
            }
            tg_auth_max_age_raw = os.environ.get("AUTOFIXER_TELEGRAM_AUTH_MAX_AGE", "").strip()
            tg_auth_max_age = int(tg_auth_max_age_raw) if tg_auth_max_age_raw.isdigit() else 86400
            tg_session_ttl_raw = os.environ.get("AUTOFIXER_TELEGRAM_SESSION_TTL", "").strip()
            tg_session_ttl = int(tg_session_ttl_raw) if tg_session_ttl_raw.isdigit() else 2592000
            server = ControlHttpServer(
                service,
                tokens=tokens,
                host=host,
                port=port,
                telegram_bot_token=os.environ.get("AUTOFIXER_TELEGRAM_BOT_TOKEN", "").strip(),
                telegram_allowed_users=tg_allowed,
                telegram_session_ttl=tg_session_ttl,
                telegram_auth_max_age=tg_auth_max_age,
            )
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
                webapp_url=os.environ.get("AUTOFIXER_TELEGRAM_WEBAPP_URL", "").strip(),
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
            backfill_res = import_telegram_export(
                export_path=args.file,
                service=service,
                matcher=matcher,
                channel_id=args.channel,
                chat_id_override=args.chat_id,
                since=args.since,
                limit=args.limit,
                apply=args.apply,
                index_only=args.index_only,
                reply=args.reply,
                bot_adapter=bot_for_reply,
            )
            print(json.dumps(backfill_res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "sprint":
            if not profiles:
                parser.error("provide --profile or --profiles-dir")
            auth = AuthContext(actor="cli", scope="control" if args.action == "refill" else "read")
            if args.action == "status":
                sprint_res = service.get_sprint_status(auth, project_id=args.project)
            else:
                sprint_res = service.refill_sprint(auth, project_id=args.project, dry_run=(not args.apply))
            print(json.dumps(sprint_res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "supervisor":
            if not profiles:
                parser.error("provide --profile or --profiles-dir")
            notify_fn = None
            notify_photo_fn = None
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

                def _notify_photo(photo_path: Path, caption: str) -> None:
                    tg_client.send_photo(admin_chat, photo_path, caption)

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
                notify_photo_fn = _notify_photo
                notify_approval_fn = _notify_approval
                notify_merge_fn = _notify_merge
            lease_probe = LocalLease(sdir / "leases")

            def _is_run_active(run_row: dict[str, Any]) -> bool:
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
                notify_fn=notify_fn,
                notify_photo_fn=notify_photo_fn,
                notify_approval_fn=notify_approval_fn,
                notify_merge_fn=notify_merge_fn,
                is_run_active_fn=_is_run_active,
                state_dir=sdir,
                lease_factory=lambda: LocalLease(sdir / "leases"),
                hosting_factory=_hosting_factory,
                runtime_deploy_hook=(
                    lambda sr_pid, sr_key: _runtime_deploy_call(
                        dry_run=False,
                        actor="supervisor",
                        trigger=f"supervisor:{sr_pid}:{sr_key}",
                        caller_unit="",
                    )
                )
                if deploy_cfg.enabled
                else None,
                auto_runtime_deploy_hook=(
                    lambda: _runtime_deploy_call(
                        dry_run=False,
                        actor="supervisor",
                        trigger="supervisor_auto_sync",
                        caller_unit="",
                    )
                )
                if (deploy_cfg.enabled and deploy_cfg.auto_sync_branch)
                else None,
            )
            sup_res = sup.sweep(
                apply=bool(args.apply),
                stale_run_minutes=max(1, int(args.stale_minutes)),
            )
            print(json.dumps(sup_res, ensure_ascii=False, indent=2))
            return 0
    finally:
        store.close()
    return 0


def _load_local_control_token() -> str:
    for key in ("AUTOFIXER_CONTROL_TOKEN", "AUTOFIXER_READ_TOKEN"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    env_file = Path(os.environ.get("AUTOFIXER_CONTROL_ENV_FILE", "~/.config/autofixer/control.env")).expanduser()
    if env_file.is_file() and not env_file.is_symlink():
        parsed: dict[str, str] = {}
        for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            k, v = line.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")
        for key in ("AUTOFIXER_CONTROL_TOKEN", "AUTOFIXER_READ_TOKEN"):
            if parsed.get(key):
                return parsed[key]
    return ""


def _run_dialog_tracker_cli(args: argparse.Namespace) -> int:
    base_url = (str(args.url or os.environ.get("AUTOFIXER_URL") or "http://127.0.0.1:8420")).rstrip("/")
    project_id = str(args.project or os.environ.get("AUTOFIXER_PROJECT_ID") or "").strip()
    task_key = str(args.task or os.environ.get("AUTOFIXER_TASK_KEY") or "").strip()
    if not project_id:
        print(json.dumps({"error": "missing --project or AUTOFIXER_PROJECT_ID"}, ensure_ascii=False))
        return 2
    token = _load_local_control_token()
    if not token:
        print(json.dumps({"error": "missing control token (AUTOFIXER_CONTROL_TOKEN or ~/.config/autofixer/control.env)"}, ensure_ascii=False))
        return 2

    method = "GET"
    payload: dict[str, Any] | None = None
    enc_pid = urllib.parse.quote(project_id, safe="")
    enc_tk = urllib.parse.quote(task_key, safe="")

    if args.action == "list":
        qs = urllib.parse.urlencode({"q": str(args.query or ""), "limit": int(args.limit or 30)})
        path = f"/api/v1/projects/{enc_pid}/tracker/tasks?{qs}"
    elif args.action == "show":
        if not task_key:
            print(json.dumps({"error": "missing --task or AUTOFIXER_TASK_KEY"}, ensure_ascii=False))
            return 2
        path = f"/api/v1/tasks/{enc_pid}/{enc_tk}/tracker"
    elif args.action == "comment":
        if not task_key:
            print(json.dumps({"error": "missing --task or AUTOFIXER_TASK_KEY"}, ensure_ascii=False))
            return 2
        method = "POST"
        path = f"/api/v1/tasks/{enc_pid}/{enc_tk}/tracker/comment"
        payload = {"text": str(args.text or "")}
    elif args.action == "update":
        if not task_key:
            print(json.dumps({"error": "missing --task or AUTOFIXER_TASK_KEY"}, ensure_ascii=False))
            return 2
        method = "POST"
        path = f"/api/v1/tasks/{enc_pid}/{enc_tk}/tracker/update"
        payload = {"requeue": bool(args.requeue)}
        if args.description is not None:
            payload["description"] = str(args.description)
        if args.append_description is not None:
            payload["append_description"] = str(args.append_description)
        if args.column:
            payload["column"] = str(args.column)
    elif args.action == "create":
        method = "POST"
        path = f"/api/v1/projects/{enc_pid}/tracker/tasks"
        payload = {
            "title": str(args.title or ""),
            "description": str(args.description or ""),
            "task_type": str(args.task_type or "Task"),
            "labels": list(args.label or []),
        }
    else:
        print(json.dumps({"error": f"unsupported action: {args.action}"}, ensure_ascii=False))
        return 2

    headers = {"Authorization": f"Bearer {token}"}
    data: bytes | None = None
    if method == "POST":
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = f"cli-{uuid4().hex[:12]}"
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            print(raw)
            return 0
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        print(err_body or json.dumps({"error": f"HTTP {exc.code}"}, ensure_ascii=False))
        return 1
    except urllib.error.URLError as exc:
        print(json.dumps({"error": str(exc.reason)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
