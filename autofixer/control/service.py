"""Unified Command/Query Service API backing CLI, HTTP/SSE, Web UI, Herdr mod, messengers, and MCP."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import threading
from typing import Any, Callable, Literal
from uuid import uuid4

from ..core.budgets import BudgetManager, enforce_dependency_order, is_task_stale, parse_task_created_ts
from ..core.models import BudgetPolicy, ProjectProfile, Task
from ..core.receipts import ReceiptStore
from ..core.security import contains_secrets, redact_text
from ..core.summary import (
    build_delivery_status,
    format_approval_summary,
    format_run_summary,
    format_status_reason,
    format_work_type_label,
)
from ..llm.executor import AgenticContext, AuthorExecutor, ContainerLLMProvider, SessionPausedError
from ..llm.providers import RejectedReply
from ..observability.journal import EventJournal
from ..observability.store import ACTIVE_LIVE_SESSION_STATUSES, TERMINAL_BOARD_STATUSES, StateStore
from ..trackers.base import ConflictError
from ..trackers.outbox import safe_transition
from ..triage.classifier import TaskClassifier
from ..vcs.merge import execute_run_merge_chain, preflight_run_merge_chain
from ..workflows.hooks import match_ui_files
from ..workflows.stages import cleanup_session_runtime_dirs
from .dialog_usage import collect_session_usage_delta, session_marker
from .health import ServiceHealthMonitor

TokenScope = Literal["read", "intake", "control"]
SCOPE_ORDER = {"read": 1, "intake": 2, "control": 3}
PANEL_DIALOG_PROJECT_ID = "__panel__"

_ACTIVE_STATUSES = {"running", "in_progress", "in_review", "fixing"}
_ATTENTION_STATUSES = {"awaiting_approval", "published", "ready_to_merge"}
_PROBLEM_STATUSES = {
    "failed",
    "rejected",
    "needs_info",
    "needs_human",
    "needs_attention",
    "budget_exhausted",
    "paused",
    "error",
    "timed_out",
}
_DONE_STATUSES = {"merged", "already_done", "obsolete", "skipped_type", "done"}

_PIPELINE_STATUS_KEYS = (
    "unlabeled",
    "deferred",
    "ready",
    "in_progress",
    "in_review",
    "fixing",
    "ready_to_merge",
    "done",
    "needs_attention",
)


def _format_blocker_badge(reason: str, label: str) -> str:
    r = str(reason or "").strip().lower()
    if r == "mcp_capability_needed":
        return f"ждёт MCP {label}"
    if r == "self_repair_needed":
        return f"ждёт самопочинку {label}"
    if r == "duplicate_of":
        return f"дубль {label}"
    return f"ждёт {label}"


def _format_blocker_label(blocker_key: str) -> str:
    raw = str(blocker_key or "").strip()
    if raw.startswith("self_repair:"):
        parts = raw.split(":", 2)
        if len(parts) == 3 and parts[2].strip():
            return parts[2].strip()
    if raw.startswith("pr:"):
        spec = raw.partition("|")[0]
        parts = spec.split(":")
        if len(parts) >= 3:
            return f"PR {parts[1]} #{parts[2]}"
    return raw


def canonical_task_status(
    status: str,
    *,
    board_status: str = "",
    has_pending_approval: bool = False,
) -> str:
    """Map internal run/board statuses 1-to-1 into the 9 canonical pipeline states.

    Explicit internal/effective statuses always take precedence over external board_status;
    board_status is only consulted as a fallback for generic/empty statuses.
    """
    if has_pending_approval:
        return "ready_to_merge"
    s = str(status or "").strip().lower()
    bs = str(board_status or "").strip().lower()

    # 1. Explicit internal/effective status takes strict priority over stale board columns.
    if s in ("published", "ready_to_merge", "awaiting_approval"):
        return "ready_to_merge"
    if s == "in_review":
        return "in_review"
    if s in ("fixing", "pr_conflict"):
        return "fixing"
    if s in ("running", "in_progress"):
        return "in_progress"
    if s in ("deferred", "feature", "held"):
        return "deferred"
    if s in ("ready", "bug", "deferred_infra"):
        return "ready"
    if s in ("merged", "already_done", "obsolete", "skipped_type", "closed_externally", "completed", "report_ready", "done"):
        return "done"
    if s == "unlabeled":
        return "unlabeled"
    if s in (
        "needs_attention",
        "failed",
        "rejected",
        "needs_info",
        "needs_human",
        "budget_exhausted",
        "error",
        "timed_out",
        "blocked",
        "quarantined",
    ):
        return "needs_attention"

    # 2. Fallback to external board_status only when status is empty or generic (queued/approved/held/paused).
    if bs == "на мердже":
        return "ready_to_merge"
    if bs == "на ревью":
        return "in_review"
    if bs == "на исправлении":
        return "fixing"
    if bs == "в работе":
        return "in_progress"
    if bs == "отложено":
        return "deferred"
    if bs == "в очереди":
        return "ready"
    if bs in ("готово", "done"):
        return "done"
    if s in ("queued", "approved", "paused") or bs in ("не размечено", "to do"):
        return "unlabeled"
    return "needs_attention"


def classify_status_group(status: str, *, has_pending_approval: bool = False) -> str:
    if has_pending_approval:
        return "attention"
    s = str(status or "").lower()
    if s in _ACTIVE_STATUSES:
        return "active"
    if s in _ATTENTION_STATUSES:
        return "attention"
    if s in _DONE_STATUSES:
        return "done"
    if s in _PROBLEM_STATUSES:
        return "problem"
    return "problem"


def _extract_fallback_title(summary: str) -> str:
    for line in str(summary or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Задача:"):
            return stripped[len("Задача:") :].strip()[:200]
    return ""


class ForbiddenError(PermissionError):
    pass


class NotFoundError(KeyError):
    pass


@dataclass(frozen=True)
class AuthContext:
    actor: str
    scope: TokenScope


class ControlService:
    """Single source of truth for all control, query, approval, and intake operations."""

    def __init__(
        self,
        *,
        store: StateStore,
        journal: EventJournal,
        budgets: BudgetManager,
        profiles: list[ProjectProfile] | None = None,
        receipt_stores: dict[str, ReceiptStore] | None = None,
        intake_handler: Callable[..., dict[str, Any]] | None = None,
        poll_handler: Callable[[], dict[str, Any]] | None = None,
        sprint_handler: Callable[[str, str, bool], dict[str, Any]] | None = None,
        approval_resume_handler: Callable[[str, str, str], dict[str, Any]] | None = None,
        hosting_factory: Callable[[str], Any] | None = None,
        merge_post_hook: Callable[[str, str, dict[str, str], str], dict[str, Any]] | None = None,
        task_sync_handler: Callable[[str, str], dict[str, Any]] | None = None,
        task_comment_handler: Callable[[str, str, str, bool], dict[str, Any]] | None = None,
        tracker_lookup: Callable[[str], Any] | None = None,
        usage_home: Path | None = None,
        health_monitor: ServiceHealthMonitor | None = None,
        router: Any | None = None,
        runtime_deploy_handler: Callable[[bool, str], dict[str, Any]] | None = None,
        runtime_deploy_status_handler: Callable[[], dict[str, Any]] | None = None,
        session_turn_runner: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
        is_lease_held_fn: Callable[[str, str], bool] | None = None,
    ):
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.profiles = {p.id: p for p in (profiles or [])}
        self.receipt_stores = dict(receipt_stores or {})
        self.intake_handler = intake_handler
        self.poll_handler = poll_handler
        self.sprint_handler = sprint_handler
        self.approval_resume_handler = approval_resume_handler
        self.hosting_factory = hosting_factory
        self.merge_post_hook = merge_post_hook
        self.task_sync_handler = task_sync_handler
        self.task_comment_handler = task_comment_handler
        self.tracker_lookup = tracker_lookup
        self.usage_home = usage_home
        self.health_monitor = health_monitor
        self.router = router
        self.runtime_deploy_handler = runtime_deploy_handler
        self.runtime_deploy_status_handler = runtime_deploy_status_handler
        self.session_turn_runner = session_turn_runner
        self.is_lease_held_fn = is_lease_held_fn

    @staticmethod
    def _require_scope(auth: AuthContext, required: TokenScope) -> None:
        if SCOPE_ORDER.get(auth.scope, 0) < SCOPE_ORDER[required]:
            raise ForbiddenError(f"scope {required!r} required; token has {auth.scope!r}")

    def _run_idempotent(
        self,
        command: str,
        idempotency_key: str | None,
        action: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        if idempotency_key:
            cached = self.store.get_idempotency(idempotency_key)
            if cached is not None:
                if cached["command"] != command:
                    raise ValueError("idempotency key reused for different command")
                return cached["response"]
        result = action()
        if idempotency_key:
            self.store.save_idempotency(idempotency_key, command, result)
        return result

    # -- Read operations (scope >= read) --

    def get_status(self, auth: AuthContext) -> dict[str, Any]:
        self._require_scope(auth, "read")
        runs = self.store.list_runs(limit=20)
        pending_approvals = self.store.list_approvals(status="pending")
        panel_msgs = self.store.count_dialog_messages(project_id=PANEL_DIALOG_PROJECT_ID).get(
            (PANEL_DIALOG_PROJECT_ID, ""), 0
        )
        return {
            "ok": True,
            "budgets": self.budgets.snapshot(),
            "projects": [
                {
                    "id": p.id,
                    "mode": p.mode,
                    "board_id": p.tracker.board_id,
                    "tracker_type": p.tracker.type,
                    "repos": sorted(p.repos),
                    "paused": self.budgets.is_paused(p.id),
                }
                for p in self.profiles.values()
            ],
            "pending_approvals": len(pending_approvals),
            "recent_runs": len(runs),
            "panel_messages_count": int(panel_msgs),
            "services": self.health_monitor.summary_services() if self.health_monitor is not None else [],
            "runtime_deploy": (
                self.runtime_deploy_status_handler()
                if self.runtime_deploy_status_handler is not None
                else {"enabled": False}
            ),
        }

    def get_services(self, auth: AuthContext) -> dict[str, Any]:
        self._require_scope(auth, "read")
        if self.health_monitor is None:
            return {"services": [], "by_project": {}, "checked_at": ""}
        return self.health_monitor.snapshot()

    def check_services(self, auth: AuthContext, *, project_id: str | None = None) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if project_id and project_id not in self.profiles:
            raise NotFoundError(f"project not found: {project_id}")
        if self.health_monitor is None:
            return {"services": [], "by_project": {}, "checked_at": ""}
        return self.health_monitor.refresh(project_id=project_id or None)

    def resolve_effective_task_state(
        self,
        *,
        project_id: str,
        last_run_status: str,
        board_status: str,
        has_pending_approval: bool,
        held: bool = False,
        waiting_blockers: list[str] | None = None,
    ) -> tuple[str, str]:
        st = str(last_run_status or "").strip().lower()
        bs = str(board_status or "").strip().lower()
        prof = self.profiles.get(project_id)
        todo_col = prof.tracker.todo.strip().lower() if prof else ""
        review_col = prof.tracker.review.strip().lower() if prof else ""
        done_col = prof.tracker.done.strip().lower() if (prof and prof.tracker.done) else ""

        if st in ("running", "in_progress"):
            return "in_progress", "active"
        if st == "in_review":
            return "in_review", "active"
        if st == "fixing":
            return "fixing", "active"
        if bs and (bs in TERMINAL_BOARD_STATUSES or bs == "готово" or (done_col and bs == done_col)):
            return (st if st in ("merged", "already_done", "obsolete", "done") else "closed_externally"), "done"
        if st in ("merged", "already_done", "obsolete", "skipped_type", "done"):
            return st, "done"
        if waiting_blockers:
            return "blocked", "problem"
        if held:
            return "held", "queued"
        if has_pending_approval or st == "awaiting_approval":
            return "awaiting_approval", "attention"
        if st == "pr_conflict":
            return "fixing", "queued"
        if st == "deferred_infra":
            return "ready", "queued"
        if st == "paused":
            return "paused", "attention"
        if st in ("published", "ready_to_merge") or bs == "на мердже":
            return "published", "attention"
        if st in ("deferred", "feature") or bs == "отложено":
            return "deferred", "queued"
        if bs == "на ревью":
            return "in_review", "active"
        if bs == "на исправлении":
            return "fixing", "active"
        if review_col and bs == review_col:
            return "published", "attention"
        if st == "budget_exhausted":
            has_headroom = self.budgets.has_daily_headroom(project_id, prof.budgets) if prof else True
            if not has_headroom:
                return "budget_exhausted", "problem"
            if not bs or not todo_col or bs in (todo_col, "не размечено", "в очереди"):
                return ("ready" if bs == "в очереди" else "queued"), "queued"
            return "budget_exhausted", "problem"
        if bs == "в очереди":
            return "ready", "queued"
        if bs == "не размечено" or (todo_col and bs == todo_col):
            return "queued", "queued"
        if st == "approved":
            return "queued", "queued"
        return (st or "needs_attention"), "problem"

    def _board_stale_days(self, board_id: str) -> int:
        matching = [
            p.backlog.stale_after_days
            for p in self.profiles.values()
            if any(t.board_id == board_id for t in p.all_trackers)
        ]
        return min(matching) if matching else 14

    def _compute_board_queue_order(
        self,
        board_id: str,
        controls: dict[str, dict[str, Any]],
        *,
        extra_queued_keys: list[str] | None = None,
    ) -> tuple[list[str], dict[str, int]]:
        """Return (ordered_runnable_keys, {task_key: 1-based position}) for a board."""
        snap = self.store.list_board_queue_items(board_id=board_id)
        stale_days = self._board_stale_days(board_id)
        entries: list[tuple[int, int, tuple[int, float], int, str]] = []
        seen: set[str] = set()
        for idx, row in enumerate(snap):
            tk = str(row["task_key"])
            if tk in seen:
                continue
            seen.add(tk)
            ctrl = controls.get(tk) or {}
            if bool(ctrl.get("held")):
                continue
            prio = int(ctrl.get("priority") or 0)
            created_str = str(row.get("created_at") or "")
            t_stub = Task(
                board_id=board_id,
                key=tk,
                version=1,
                title="",
                description="",
                status=str(row.get("status") or ""),
                created_at=created_str,
            )
            stale_rank = 1 if is_task_stale(t_stub, stale_days) else 0
            ts = parse_task_created_ts(created_str)
            created_rank = (0, -ts) if ts is not None else (1, 0.0)
            entries.append((-prio, stale_rank, created_rank, int(row.get("board_position", idx)), tk))
        for extra_idx, tk in enumerate(extra_queued_keys or []):
            if tk in seen:
                continue
            seen.add(tk)
            ctrl = controls.get(tk) or {}
            if bool(ctrl.get("held")):
                continue
            prio = int(ctrl.get("priority") or 0)
            entries.append((-prio, 0, (1, 0.0), len(snap) + extra_idx, tk))
        entries.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
        dep_pairs = [
            (str(d["blocker_key"]), str(d["blocked_key"]))
            for d in self.store.list_dependencies(status="waiting")
            if str(d.get("board_id") or "") == board_id and ":" not in str(d.get("blocker_key") or "")
        ]
        ordered = enforce_dependency_order([x[4] for x in entries], dep_pairs)
        return ordered, {tk: pos + 1 for pos, tk in enumerate(ordered)}

    @staticmethod
    def _workspace_root(p: ProjectProfile) -> str:
        paths = [str(r.path.expanduser()) for r in p.repos.values()]
        if not paths:
            return ""
        if len(paths) == 1:
            return paths[0]
        try:
            common = os.path.commonpath(paths)
            return common if common not in ("", "/") else paths[0]
        except ValueError:
            return paths[0]

    def _serialize_project(
        self,
        p: ProjectProfile,
        *,
        day: str,
        active_by_project: dict[str, int],
        polls: dict[str, dict[str, Any]],
        msg_counts: dict[tuple[str, str], int] | None = None,
        include_detail: bool = False,
    ) -> dict[str, Any]:
        daily_tokens, daily_cost = self.store.get_daily_usage(day, project_id=p.id)
        eff_pol = self.budgets.effective_policy(p.id, p.budgets)
        eff_conc = self.budgets.effective_concurrency(p.id, p.max_concurrency)
        overrides = self.budgets.get_project_limit_overrides(p.id)
        cb_reason = self.store.get_flag(f"auto_merge_paused:{p.id}") or ""
        pm_stats = (
            self.store.count_post_merge_checks(project_id=p.id)
            if hasattr(self.store, "count_post_merge_checks")
            else {"passed": 0, "failed": 0, "total": 0}
        )
        item: dict[str, Any] = {
            "id": p.id,
            "mode": p.mode,
            "paused": self.budgets.is_paused(p.id),
            "autonomy": {
                "auto_merge": p.autonomy.auto_merge,
                "auto_merge_paused": bool(cb_reason),
                "auto_merge_pause_reason": cb_reason,
                "stage_verify_enabled": bool(p.autonomy.stage_verify_cmd),
                "post_merge_check_enabled": bool(p.autonomy.post_merge_check_cmd),
                "post_merge_stats": pm_stats,
            },
            "workspace_root": self._workspace_root(p),
            "repos": {
                alias: {
                    "base": r.base,
                    "delivery": r.delivery.mode,
                    **(
                        {
                            "provider": r.delivery.provider,
                            "target_branch": r.delivery.target_branch,
                            "path": str(r.path.expanduser()),
                            "verify_commands": list(r.verify_commands),
                        }
                        if include_detail
                        else {}
                    ),
                }
                for alias, r in p.repos.items()
            },
            "tracker": {"board_id": p.tracker.board_id, "type": p.tracker.type},
            "budgets": {
                "max_tokens_per_task": eff_pol.max_tokens_per_task,
                "max_cost_usd_per_task": eff_pol.max_cost_usd_per_task,
                "daily_tokens": eff_pol.daily_tokens,
                "daily_cost_usd": eff_pol.daily_cost_usd,
            },
            "default_budgets": {
                "max_tokens_per_task": p.budgets.max_tokens_per_task,
                "max_cost_usd_per_task": p.budgets.max_cost_usd_per_task,
                "daily_tokens": p.budgets.daily_tokens,
                "daily_cost_usd": p.budgets.daily_cost_usd,
                "max_concurrency": p.max_concurrency,
            },
            "max_concurrency": eff_conc,
            "limits_overridden": bool(overrides),
            "limit_overrides": overrides,
            "usage": {
                "day": day,
                "daily_cost_usd": round(daily_cost, 6),
                "daily_tokens": daily_tokens,
                "active_runs": int(active_by_project.get(p.id, 0)),
            },
            "last_poll": polls.get(p.id),
            "sprint_enabled": bool(p.sprint.use_active_sprint),
            "messages_count": int((msg_counts or {}).get((p.id, ""), 0)),
            "services": self.health_monitor.services_for_project(p.id) if self.health_monitor is not None else [],
            "auto_merge": p.autonomy.auto_merge,
            "models": (
                self.router.effective_models_for_project(p.id, p.models)
                if self.router is not None and hasattr(self.router, "effective_models_for_project")
                else {
                    "worker": p.models.worker,
                    "reviewer": p.models.reviewer,
                    "fast": p.models.fast,
                    "override": self.store.get_model_override(p.id),
                }
            ),
        }
        if include_detail:
            item["sprint_config"] = {
                "use_active_sprint": bool(p.sprint.use_active_sprint),
                "refill_enabled": bool(p.sprint.refill_enabled),
                "min_active_tasks": p.sprint.min_active_tasks,
                "max_active_tasks": p.sprint.max_active_tasks,
                "stalled_hours": p.sprint.stalled_hours,
            }
            item["recent_events"] = self.store.list_events(project_id=p.id, limit=20)
        return item

    def list_projects(self, auth: AuthContext) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        snap = self.budgets.snapshot()
        day = str(snap["day"])
        raw_active = snap.get("active_by_project")
        active_by_project = {str(k): int(v) for k, v in raw_active.items()} if isinstance(raw_active, dict) else {}
        polls = self.store.get_latest_board_polls()
        msg_counts = self.store.count_dialog_messages()
        return [
            self._serialize_project(p, day=day, active_by_project=active_by_project, polls=polls, msg_counts=msg_counts)
            for p in self.profiles.values()
        ]

    def get_models(self, auth: AuthContext) -> dict[str, Any]:
        self._require_scope(auth, "read")
        tiers: list[dict[str, Any]] = []
        defaults: dict[str, Any] = {"worker": "", "reviewer": "", "reviewer_fallback": [], "fast": ""}
        if self.router is not None and hasattr(self.router, "catalog"):
            cat = self.router.catalog
            for name, spec in sorted(cat.tiers.items()):
                tiers.append(
                    {
                        "name": name,
                        "provider": spec.provider,
                        "model": spec.model,
                        "effort": spec.effort,
                        "cost_per_1k_input_usd": spec.cost_per_1k_input_usd,
                        "cost_per_1k_output_usd": spec.cost_per_1k_output_usd,
                    }
                )
            cat_def = getattr(cat, "defaults", None)
            if cat_def is not None:
                defaults = {
                    "worker": cat_def.worker,
                    "reviewer": cat_def.reviewer,
                    "reviewer_fallback": list(cat_def.reviewer_fallback),
                    "fast": cat_def.fast,
                }
        overrides = self.store.list_model_overrides()
        projects_map: dict[str, dict[str, Any]] = {}
        for pid, prof in sorted(self.profiles.items()):
            if self.router is not None and hasattr(self.router, "effective_models_for_project"):
                projects_map[pid] = self.router.effective_models_for_project(pid, prof.models)
            else:
                projects_map[pid] = {
                    "worker": prof.models.worker,
                    "worker_model": prof.models.worker,
                    "reviewer": prof.models.reviewer,
                    "reviewer_model": prof.models.reviewer,
                    "fast": prof.models.fast,
                    "fast_model": prof.models.fast,
                    "override": overrides["projects"].get(pid, {}),
                }
        return {
            "tiers": tiers,
            "defaults": defaults,
            "global_override": overrides["global"],
            "projects": projects_map,
        }

    def set_models(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        worker: str | None = None,
        reviewer: str | None = None,
        fast: str | None = None,
        reset: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        pid = (project_id or "").strip() or None
        if pid is not None and pid not in self.profiles:
            raise NotFoundError(f"project not found: {pid}")
        catalog_tiers = (
            set(self.router.catalog.tiers.keys())
            if self.router is not None and hasattr(self.router, "catalog")
            else set()
        )
        if not reset:
            for role_name, val in (("worker", worker), ("reviewer", reviewer), ("fast", fast)):
                if val is None:
                    continue
                cleaned = str(val).strip()
                if cleaned and catalog_tiers and cleaned not in catalog_tiers:
                    raise ValueError(f"unknown tier {cleaned!r} for {role_name}")

        def _do() -> dict[str, Any]:
            saved = self.store.set_model_override(
                pid,
                worker=worker,
                reviewer=reviewer,
                fast=fast,
                reset=reset,
            )
            op_id = str(uuid4())
            self.journal.emit(
                op_id,
                "models_updated",
                "confirmed",
                {"scope": pid or "global", "override": saved, "reset": bool(reset), "actor": auth.actor},
                project_id=pid or "",
            )
            res = self.get_models(auth)
            res["scope"] = pid or "global"
            res["override"] = saved
            return res

        return self._run_idempotent(f"set_models:{pid or 'global'}", idempotency_key, _do)

    def get_project_detail(self, auth: AuthContext, project_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        prof = self.profiles.get(project_id)
        if prof is None:
            raise NotFoundError(f"project not found: {project_id}")
        snap = self.budgets.snapshot()
        day = str(snap["day"])
        raw_active = snap.get("active_by_project")
        active_by_project = {str(k): int(v) for k, v in raw_active.items()} if isinstance(raw_active, dict) else {}
        polls = self.store.get_latest_board_polls()
        msg_counts = self.store.count_dialog_messages(project_id=project_id)
        return self._serialize_project(
            prof, day=day, active_by_project=active_by_project, polls=polls, msg_counts=msg_counts, include_detail=True
        )

    def resume_project_auto_merge(
        self,
        auth: AuthContext,
        project_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Reset a project's auto-merge circuit breaker after operator review of a post-merge regression."""
        self._require_scope(auth, "control")
        if project_id not in self.profiles:
            raise NotFoundError(f"project not found: {project_id}")

        def _do() -> dict[str, Any]:
            was_paused = self.store.delete_flag(f"auto_merge_paused:{project_id}")
            self.journal.emit(
                str(uuid4()),
                "auto_merge_resumed",
                "confirmed",
                {"project_id": project_id, "was_paused": was_paused, "actor": auth.actor},
                project_id=project_id,
            )
            return {
                "ok": True,
                "project_id": project_id,
                "was_paused": was_paused,
                "project": self.get_project_detail(auth, project_id),
            }

        return self._run_idempotent(f"resume_auto_merge:{project_id}", idempotency_key, _do)

    def _compact_approval(self, ap: dict[str, Any]) -> dict[str, Any]:
        return {
            "approval_id": ap["approval_id"],
            "run_id": ap["run_id"],
            "project_id": ap["project_id"],
            "kind": ap["kind"],
            "task_key": ap.get("task_key", ""),
            "task_title": ap.get("task_title", ""),
            "human_summary": ap.get("human_summary", ""),
            "created_at": ap.get("created_at", ""),
        }

    def list_tasks(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        status_group: str | None = None,
        status: str | None = None,
        work_type: str | None = None,
        query: str | None = None,
        sort: str = "attention",
        limit: int = 100,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        self._require_scope(auth, "read")
        runs = self.store.list_all_runs_summary(project_id=project_id or None)
        run_durations = self.store.resolve_run_durations(runs)
        all_approvals = self.list_approvals(auth, status=None)
        ap_by_run: dict[str, dict[str, Any]] = {}
        ap_by_task: dict[tuple[str, str], dict[str, Any]] = {}
        ap_title_by_task: dict[tuple[str, str], str] = {}
        for ap in all_approvals:
            tk = str(ap.get("task_key") or "")
            tt = str(ap.get("task_title") or "")
            if tk and tt and (str(ap["project_id"]), tk) not in ap_title_by_task:
                ap_title_by_task[(str(ap["project_id"]), tk)] = tt
            if ap.get("status") != "pending":
                continue
            if ap.get("run_id"):
                ap_by_run[str(ap["run_id"])] = ap
            if tk:
                ap_by_task[(str(ap["project_id"]), tk)] = ap

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        active_run_ids: list[str] = []
        for r in runs:
            key = (str(r["project_id"]), str(r["task_key"]))
            r_dur, _ = run_durations.get(str(r["run_id"]), (0.0, False))
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "latest": r,
                    "attempts_count": 1,
                    "total_cost_usd": float(r.get("cost_usd") or 0.0),
                    "total_tokens": int(r.get("tokens_used") or 0),
                    "total_duration_seconds": r_dur,
                    "latest_duration_seconds": r_dur,
                    "task_title": str(r.get("task_title") or ""),
                    "ticket_url": str(r.get("ticket_url") or ""),
                    "sprint_id": str(r.get("sprint_id") or ""),
                }
                grouped[key] = entry
                if r.get("status") in ("running", "published"):
                    active_run_ids.append(str(r["run_id"]))
            else:
                entry["attempts_count"] += 1
                entry["total_cost_usd"] += float(r.get("cost_usd") or 0.0)
                entry["total_tokens"] += int(r.get("tokens_used") or 0)
                entry["total_duration_seconds"] += r_dur
                if not entry["task_title"] and r.get("task_title"):
                    entry["task_title"] = str(r["task_title"])
                if not entry["ticket_url"] and r.get("ticket_url"):
                    entry["ticket_url"] = str(r["ticket_url"])
                if not entry["sprint_id"] and r.get("sprint_id"):
                    entry["sprint_id"] = str(r["sprint_id"])

        latest_events = self.store.get_latest_events_for_runs(active_run_ids)
        delivery_run_ids = [
            str(e["latest"]["run_id"])
            for e in grouped.values()
            if e["latest"].get("run_id")
        ]
        delivery_events_by_run = (
            self.store.get_delivery_events_for_runs(delivery_run_ids)
            if hasattr(self.store, "get_delivery_events_for_runs")
            else {}
        )
        cb_paused_projects = {
            pid_k: bool(self.store.get_flag(f"auto_merge_paused:{pid_k}"))
            for pid_k in self.profiles
        }
        msg_counts = self.store.count_dialog_messages(project_id=project_id or None)
        dlg_usage = self.store.sum_dialog_usage_by_task(project_id=project_id or None)
        all_controls = self.store.list_all_queue_controls()
        waiting_deps_by_task: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for dep in self.store.list_dependencies(status="waiting", project_id=project_id or None):
            dpid = str(dep.get("project_id") or "")
            dtk = str(dep.get("blocked_key") or "")
            if dpid and dtk:
                lbl = _format_blocker_label(str(dep.get("blocker_key") or ""))
                rsn = str(dep.get("reason") or "")
                waiting_deps_by_task.setdefault((dpid, dtk), []).append(
                    {
                        "dep_id": str(dep.get("dep_id") or ""),
                        "blocker_key": str(dep.get("blocker_key") or ""),
                        "label": lbl,
                        "badge": _format_blocker_badge(rsn, lbl),
                        "reason": rsn,
                    }
                )
        q_norm = (query or "").strip().lower()
        wt_norm = (work_type or "").strip().lower()

        run_board_keys: set[tuple[str, str]] = set()
        for (pid, tk), entry in grouped.items():
            bid = str(entry["latest"].get("board_id") or "")
            if not bid and pid in self.profiles:
                bid = self.profiles[pid].tracker.board_id
            if bid:
                run_board_keys.add((bid, tk))

        board_primary_profile: dict[str, ProjectProfile] = {}
        for p in sorted(
            self.profiles.values(),
            key=lambda prof: (1 if prof.mode == "self_repair" else 0, -len(prof.repos), prof.id),
        ):
            for tcfg in p.all_trackers:
                board_primary_profile.setdefault(tcfg.board_id, p)
        if project_id and project_id in self.profiles:
            sel_prof = self.profiles[project_id]
            for tcfg in sel_prof.all_trackers:
                board_primary_profile[tcfg.board_id] = sel_prof

        internal_by_bk: dict[tuple[str, str], dict[str, Any]] = {}
        if hasattr(self.store, "list_internal_tasks"):
            for it_row in self.store.list_internal_tasks():
                internal_by_bk[(str(it_row["board_id"]), str(it_row["task_key"]))] = it_row

        unrun_items: list[tuple[str, dict[str, Any]]] = []
        seen_unrun: set[tuple[str, str]] = set()
        for bq in self.store.list_board_queue_items():
            bid = str(bq["board_id"])
            tk = str(bq["task_key"])
            if (bid, tk) in run_board_keys or (bid, tk) in seen_unrun:
                continue
            it_row_opt = internal_by_bk.get((bid, tk))
            bound_pid = str(it_row_opt.get("project_id") or "") if it_row_opt else ""
            owner = self.profiles.get(bound_pid) if bound_pid else board_primary_profile.get(bid)
            if owner is None:
                continue
            if project_id and owner.id != project_id:
                continue
            seen_unrun.add((bid, tk))
            merged_bq = dict(bq)
            if it_row_opt is not None:
                merged_bq["_internal_stage"] = str(it_row_opt.get("stage") or "")
                if it_row_opt.get("work_type"):
                    merged_bq["work_type"] = str(it_row_opt.get("work_type") or "")
            unrun_items.append((owner.id, merged_bq))
        for (bid, tk), it_row in internal_by_bk.items():
            if (bid, tk) in run_board_keys or (bid, tk) in seen_unrun:
                continue
            bound_pid = str(it_row.get("project_id") or "")
            owner = self.profiles.get(bound_pid) if bound_pid else board_primary_profile.get(bid)
            if owner is None:
                continue
            if project_id and owner.id != project_id:
                continue
            seen_unrun.add((bid, tk))
            unrun_items.append(
                (
                    owner.id,
                    {
                        "board_id": bid,
                        "task_key": tk,
                        "title": str(it_row.get("title") or ""),
                        "status": str(it_row.get("board_status") or ""),
                        "ticket_url": str(it_row.get("ticket_url") or ""),
                        "task_type": str(it_row.get("task_type") or ""),
                        "work_type": str(it_row.get("work_type") or ""),
                        "sprint_id": str(it_row.get("sprint_id") or ""),
                        "created_at": str(it_row.get("created_at") or ""),
                        "synced_at": str(it_row.get("synced_at") or it_row.get("updated_at") or ""),
                        "_internal_stage": str(it_row.get("stage") or ""),
                    },
                )
            )

        items: list[dict[str, Any]] = []
        extra_queued_by_board: dict[str, list[str]] = {}
        for (pid, tk), entry in grouped.items():
            latest = entry["latest"]
            run_id = str(latest["run_id"])
            bid = str(latest.get("board_id") or "") or (self.profiles[pid].tracker.board_id if pid in self.profiles else "")
            matched_ap: dict[str, Any] | None = ap_by_run.get(run_id) or ap_by_task.get((pid, tk))
            human_summary = format_run_summary(latest)
            title = entry["task_title"]
            if not title and matched_ap and matched_ap.get("task_title"):
                title = str(matched_ap["task_title"])
            if not title:
                title = ap_title_by_task.get((pid, tk), "")
            if not title:
                title = _extract_fallback_title(str(latest.get("summary") or ""))

            if wt_norm and str(latest.get("work_type") or "").lower() != wt_norm:
                continue
            if q_norm:
                ctrl_q = all_controls.get((bid, tk)) or {}
                hay = " ".join(
                    [
                        pid,
                        tk,
                        title,
                        str(latest.get("branch") or ""),
                        str(latest.get("board_status") or ""),
                        str(latest.get("summary") or ""),
                        str(ctrl_q.get("reason") or ""),
                        human_summary,
                    ]
                ).lower()
                if q_norm not in hay:
                    continue

            ev = latest_events.get(run_id)
            st = str(latest.get("status") or "")
            board_status = str(latest.get("board_status") or "")
            ctrl = all_controls.get((bid, tk)) or {}
            is_held = bool(ctrl.get("held"))
            blockers = waiting_deps_by_task.get((pid, tk), [])
            eff_status, group = self.resolve_effective_task_state(
                project_id=pid,
                last_run_status=st,
                board_status=board_status,
                has_pending_approval=matched_ap is not None,
                held=is_held,
                waiting_blockers=[b["label"] for b in blockers],
            )
            it_row_run = internal_by_bk.get((bid, tk))
            rs_proj = self.receipt_stores.get(pid)
            is_quarantined = bool(rs_proj is not None and rs_proj.is_quarantined(tk))
            if it_row_run is not None and not is_held and not blockers and matched_ap is None:
                ist = str(it_row_run.get("stage") or "")
                if ist == "ready" and group != "active":
                    if is_quarantined:
                        eff_status, group = "quarantined", "problem"
                    else:
                        eff_status, group = "ready", "queued"
                elif ist == "unlabeled" and group != "active":
                    eff_status, group = "queued", "queued"
                elif ist == "needs_attention" and group != "active":
                    eff_status, group = (st if st in _PROBLEM_STATUSES else "needs_attention"), "problem"
                elif ist == "deferred" and group != "active":
                    eff_status, group = "deferred", "queued"
                elif ist == "done":
                    eff_status, group = (st if st in ("merged", "done", "already_done", "obsolete") else "closed_externally"), "done"
            if eff_status in ("queued", "ready", "pr_conflict", "fixing") and bid:
                extra_queued_by_board.setdefault(bid, []).append(tk)
            dlg_tok, dlg_cost = dlg_usage.get((pid, tk), (0, 0.0))
            prof_obj = self.profiles.get(pid)
            tracker_type = prof_obj.tracker.type if prof_obj is not None else ""
            eff_wt = str(latest.get("work_type") or (it_row_run.get("work_type") if it_row_run else "") or "")
            eff_tt = str(it_row_run.get("task_type") if it_row_run else "")
            simple_st_val = canonical_task_status(
                eff_status,
                board_status=board_status,
                has_pending_approval=matched_ap is not None,
            )
            gate_reason = ""
            if simple_st_val == "ready_to_merge" and ev and ev.get("stage") == "auto_merge":
                raw_ev_det = ev.get("details")
                ev_det: dict[str, Any] = raw_ev_det if isinstance(raw_ev_det, dict) else {}
                if ev_det.get("eligible") is False:
                    gate_reason = str(ev_det.get("reason") or "")
            ui_pending_feed = False
            if (
                prof_obj is not None
                and st == "merged"
                and prof_obj.autonomy.ui_post_merge_cmd
                and prof_obj.autonomy.ui_path_patterns
                and self.store.get_flag(f"supervisor:ui_post_merge:{run_id}") is None
            ):
                raw_diff_feed = str(latest.get("diff_text") or "")
                if not raw_diff_feed:
                    full_r = self.store.get_run(run_id)
                    raw_diff_feed = str((full_r or {}).get("diff_text") or "")
                diff_files_feed = [
                    ln[6:].strip()
                    for ln in raw_diff_feed.splitlines()
                    if ln.startswith("+++ b/") and ln[6:].strip() != "/dev/null"
                ]
                ui_pending_feed = bool(match_ui_files(diff_files_feed, prof_obj.autonomy.ui_path_patterns))
            delivery_st = build_delivery_status(
                events=delivery_events_by_run.get(run_id, []),
                run_status=st,
                simple_status=simple_st_val,
                pr_urls=latest.get("pr_urls") or {},
                expected_post_merge_windows=prof_obj.autonomy.post_merge_check_delays_min if prof_obj is not None else (),
                stage_verify_enabled=bool(prof_obj.autonomy.stage_verify_cmd) if prof_obj is not None else False,
                post_merge_enabled=bool(prof_obj.autonomy.post_merge_check_cmd) if prof_obj is not None else False,
                ui_verify_enabled=(
                    bool(prof_obj.autonomy.ui_stage_verify_cmd or prof_obj.autonomy.ui_post_merge_cmd)
                    if prof_obj is not None
                    else False
                ),
                ui_verify_pending=ui_pending_feed,
                auto_merge_mode=prof_obj.autonomy.auto_merge if prof_obj is not None else "off",
                auto_merge_paused=cb_paused_projects.get(pid, False),
            )
            if not gate_reason and delivery_st is not None:
                gate_reason = str(delivery_st.get("gate_reason") or "")
            items.append(
                {
                    "project_id": pid,
                    "board_id": bid,
                    "tracker_type": tracker_type,
                    "task_key": tk,
                    "task_title": title,
                    "ticket_url": entry["ticket_url"],
                    "latest_run_id": run_id,
                    "task_version": int(latest.get("task_version") or 0),
                    "work_type": eff_wt,
                    "work_type_label": format_work_type_label(eff_wt, eff_tt),
                    "complexity": str(latest.get("complexity") or ""),
                    "status": st,
                    "last_run_status": st,
                    "effective_status": eff_status,
                    "simple_status": simple_st_val,
                    "delivery_status": delivery_st,
                    "status_reason": format_status_reason(
                        simple_status=simple_st_val,
                        effective_status=eff_status,
                        last_run_status=st,
                        work_type=eff_wt,
                        summary=str(latest.get("summary") or ""),
                        gate_reason=gate_reason,
                    ),
                    "board_status": board_status,
                    "board_synced_at": str(latest.get("board_synced_at") or ""),
                    "sprint_id": entry["sprint_id"],
                    "status_group": group,
                    "blocked_by": blockers,
                    "current_stage": ev["stage"] if (ev and st == "running") else "",
                    "current_stage_state": ev["state"] if (ev and st == "running") else "",
                    "attempts_count": int(entry["attempts_count"]),
                    "total_cost_usd": round(float(entry["total_cost_usd"]) + dlg_cost, 6),
                    "total_tokens": int(entry["total_tokens"]) + dlg_tok,
                    "total_duration_seconds": round(float(entry["total_duration_seconds"]), 1),
                    "latest_duration_seconds": round(float(entry["latest_duration_seconds"]), 1),
                    "dialog_cost_usd": round(dlg_cost, 6),
                    "dialog_tokens": dlg_tok,
                    "latest_cost_usd": round(float(latest.get("cost_usd") or 0.0), 6),
                    "branch": str(latest.get("branch") or ""),
                    "pr_urls": latest.get("pr_urls") or {},
                    "human_summary": human_summary,
                    "updated_at": str(latest.get("updated_at") or ""),
                    "messages_count": int(msg_counts.get((pid, tk), 0)),
                    "pending_approval": self._compact_approval(matched_ap) if matched_ap is not None else None,
                    "queue_priority": int(ctrl.get("priority") or 0),
                    "queue_position": None,
                    "held": is_held,
                    "hold_reason": str(ctrl.get("reason") or ""),
                    "live_session": self._active_live_session_for_task(pid, tk),
                }
            )

        for owner_pid, bq in unrun_items:
            bid = str(bq["board_id"])
            tk = str(bq["task_key"])
            title = str(bq.get("title") or "")
            board_status = str(bq.get("status") or "")
            wtype = str(bq.get("work_type") or bq.get("task_type") or "").lower()
            if wt_norm and wtype != wt_norm:
                continue
            if q_norm and q_norm not in f"{owner_pid} {tk} {title} {board_status}".lower():
                continue
            ctrl = all_controls.get((bid, tk)) or {}
            is_held = bool(ctrl.get("held"))
            bs_low = board_status.strip().lower()
            ist = str(bq.get("_internal_stage") or "")
            if is_held:
                eff_status, u_group = "held", "queued"
            elif ist == "ready" or bs_low == "в очереди":
                eff_status, u_group = "ready", "queued"
            elif ist == "deferred" or bs_low == "отложено":
                eff_status, u_group = "deferred", "queued"
            elif ist == "done":
                eff_status, u_group = "done", "done"
            elif ist == "needs_attention":
                eff_status, u_group = "needs_attention", "problem"
            elif ist in ("in_progress", "in_review", "fixing"):
                eff_status, u_group = ist, "active"
            elif ist == "ready_to_merge":
                eff_status, u_group = "ready_to_merge", "attention"
            else:
                eff_status, u_group = "queued", "queued"
            simple_st = ist if (ist in ("unlabeled", "deferred", "ready", "in_progress", "in_review", "fixing", "ready_to_merge", "done", "needs_attention") and not is_held) else canonical_task_status(eff_status, board_status=board_status)
            if eff_status in ("queued", "ready") and bid:
                extra_queued_by_board.setdefault(bid, []).append(tk)
            dlg_tok, dlg_cost = dlg_usage.get((owner_pid, tk), (0, 0.0))
            owner_prof = self.profiles.get(owner_pid)
            owner_tracker_type = owner_prof.tracker.type if owner_prof is not None else ""
            items.append(
                {
                    "project_id": owner_pid,
                    "board_id": bid,
                    "tracker_type": owner_tracker_type,
                    "task_key": tk,
                    "task_title": title,
                    "ticket_url": str(bq.get("ticket_url") or ""),
                    "latest_run_id": "",
                    "task_version": 0,
                    "work_type": wtype,
                    "work_type_label": format_work_type_label(wtype, str(bq.get("task_type") or "")),
                    "complexity": "",
                    "status": eff_status,
                    "last_run_status": "",
                    "effective_status": eff_status,
                    "simple_status": simple_st,
                    "delivery_status": None,
                    "status_reason": format_status_reason(
                        simple_status=simple_st,
                        effective_status=eff_status,
                        work_type=wtype,
                    ),
                    "board_status": board_status,
                    "board_synced_at": str(bq.get("synced_at") or ""),
                    "sprint_id": str(bq.get("sprint_id") or ""),
                    "status_group": u_group,
                    "blocked_by": [],
                    "current_stage": "",
                    "current_stage_state": "",
                    "attempts_count": 0,
                    "total_cost_usd": round(dlg_cost, 6),
                    "total_tokens": dlg_tok,
                    "total_duration_seconds": 0.0,
                    "latest_duration_seconds": 0.0,
                    "dialog_cost_usd": round(dlg_cost, 6),
                    "dialog_tokens": dlg_tok,
                    "latest_cost_usd": 0.0,
                    "branch": "",
                    "pr_urls": {},
                    "human_summary": "Ожидает запуска в очереди" if not is_held else "Исключена из автозапуска (не брать)",
                    "updated_at": str(bq.get("synced_at") or ""),
                    "messages_count": int(msg_counts.get((owner_pid, tk), 0)),
                    "pending_approval": None,
                    "queue_priority": int(ctrl.get("priority") or 0),
                    "queue_position": None,
                    "held": is_held,
                    "hold_reason": str(ctrl.get("reason") or ""),
                    "live_session": self._active_live_session_for_task(owner_pid, tk),
                }
            )

        board_pos_cache: dict[str, dict[str, int]] = {}
        queued_items: list[dict[str, Any]] = []
        for it in items:
            if it["effective_status"] in ("queued", "ready", "pr_conflict") and it["board_id"]:
                bid = str(it["board_id"])
                if bid not in board_pos_cache:
                    b_ctrl = {k: v for (b, k), v in all_controls.items() if b == bid}
                    _, pos_map = self._compute_board_queue_order(
                        bid, b_ctrl, extra_queued_keys=extra_queued_by_board.get(bid, [])
                    )
                    board_pos_cache[bid] = pos_map
                bpos = board_pos_cache[bid].get(str(it["task_key"]))
                it["board_queue_position"] = bpos
                it["queue_position"] = bpos
                queued_items.append(it)
            else:
                it["board_queue_position"] = None

        if not project_id and queued_items:
            def _global_queue_key(it: dict[str, Any]) -> tuple[int, str, int]:
                prof_it = self.profiles.get(str(it.get("project_id") or ""))
                is_sr = 0 if (prof_it is not None and prof_it.mode == "self_repair") else 1
                bid = str(it.get("board_id") or "")
                bpos = int(it["board_queue_position"]) if it.get("board_queue_position") is not None else 999998
                return (is_sr, bid, bpos)

            for g_idx, q_it in enumerate(sorted(queued_items, key=_global_queue_key), start=1):
                q_it["queue_position"] = g_idx

        board_sprints = self.store.list_board_sprints()

        def _is_closed_sprint_done(it: dict[str, Any]) -> bool:
            if it["status_group"] != "done":
                return False
            t_type = str(it.get("tracker_type") or "").strip().lower()
            if t_type in ("github", "forgejo"):
                return True
            bid = str(it.get("board_id") or "")
            prof_it = self.profiles.get(str(it.get("project_id") or ""))
            if prof_it is not None and bid and bid != prof_it.tracker.board_id:
                return True
            sprints = board_sprints.get(bid) or []
            if not sprints:
                return False
            sid = str(it.get("sprint_id") or "").strip()
            if sid:
                for sp in sprints:
                    if str(sp.get("sprint_id") or "") == sid:
                        return str(sp.get("status") or "").strip().lower() in ("closed", "completed")
                return False
            upd_day = str(it.get("updated_at") or "")[:10]
            if not upd_day:
                return False
            for sp in sprints:
                st_sp = str(sp.get("status") or "").strip().lower()
                s_day = str(sp.get("start_day") or "")[:10]
                e_day = str(sp.get("end_day") or "")[:10]
                if st_sp == "active" and s_day and upd_day < s_day:
                    return True
                if st_sp in ("closed", "completed") and e_day and upd_day <= e_day:
                    return True
            return False

        archived_done_count = 0
        visible_items: list[dict[str, Any]] = []
        for it in items:
            if _is_closed_sprint_done(it):
                archived_done_count += 1
                if not include_archived:
                    continue
            visible_items.append(it)
        items = visible_items

        status_counts: dict[str, int] = {
            "all": len(items),
            "active": 0,
            "queued": 0,
            "attention": 0,
            "problem": 0,
            "done": 0,
            "unlabeled": 0,
            "deferred": 0,
            "ready": 0,
            "in_progress": 0,
            "in_review": 0,
            "fixing": 0,
            "ready_to_merge": 0,
            "needs_attention": 0,
        }
        raw_status_counts: dict[str, int] = {}
        for it in items:
            grp = str(it["status_group"])
            if grp in ("active", "queued", "attention", "problem", "done"):
                status_counts[grp] += 1
            simple = str(it.get("simple_status") or "")
            if simple in status_counts and simple != "done":
                status_counts[simple] += 1
            raw_st = str(it["effective_status"])
            raw_status_counts[raw_st] = raw_status_counts.get(raw_st, 0) + 1

        sg_norm = (status_group or "").strip().lower()
        st_norm = (status or "").strip().lower()
        if sg_norm and sg_norm != "all":
            if sg_norm in _PIPELINE_STATUS_KEYS:
                items = [it for it in items if str(it.get("simple_status") or "") == sg_norm]
            else:
                items = [it for it in items if it["status_group"] == sg_norm]
        if st_norm:
            items = [
                it
                for it in items
                if str(it["effective_status"]).lower() == st_norm
                or str(it["status"]).lower() == st_norm
                or str(it.get("simple_status") or "").lower() == st_norm
            ]

        # Stable multi-key sorting
        items.sort(key=lambda it: str(it["updated_at"]), reverse=True)
        sort_key = (sort or "attention").strip().lower()
        if sort_key == "cost":
            items.sort(key=lambda it: float(it["total_cost_usd"]), reverse=True)
        elif sort_key == "attempts":
            items.sort(key=lambda it: int(it["attempts_count"]), reverse=True)
        elif sort_key == "updated":
            pass
        else:
            def _attention_rank(it: dict[str, Any]) -> tuple[int, int, int, int]:
                prof_it = self.profiles.get(str(it.get("project_id") or ""))
                is_sr = 0 if (prof_it is not None and prof_it.mode == "self_repair") else 1
                if it["pending_approval"] is not None or it["effective_status"] == "awaiting_approval":
                    return (0, is_sr, 0, 0)
                if it["effective_status"] in ("running", "in_progress", "in_review", "fixing"):
                    return (1, is_sr, 0, 0)
                if it["effective_status"] in ("published", "ready_to_merge"):
                    return (2, is_sr, 0, 0)
                if it["status_group"] == "queued":
                    if it["held"]:
                        return (3, 1, 1, 999999)
                    pos = int(it["queue_position"]) if it["queue_position"] is not None else 999998
                    return (3, is_sr, 0, pos)
                if it["status_group"] == "problem":
                    return (4, is_sr, 0, 0)
                return (5, is_sr, 0, 0)

            items.sort(key=_attention_rank)

        capped = min(max(1, limit), 200)
        return {
            "tasks": items[:capped],
            "total": len(items),
            "archived_done_count": archived_done_count,
            "status_counts": status_counts,
            "raw_status_counts": raw_status_counts,
        }

    def get_task_detail(self, auth: AuthContext, project_id: str, task_key: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        runs = self.store.list_runs_for_task(project_id, task_key, limit=50)
        prof = self.profiles.get(project_id)
        workspace_root = self._workspace_root(prof) if prof is not None else ""
        project_repos = (
            {
                alias: {
                    "path": str(r.path.expanduser()),
                    "base": r.base,
                    "verify_commands": list(r.verify_commands),
                }
                for alias, r in prof.repos.items()
            }
            if prof is not None
            else {}
        )
        msg_counts = self.store.count_dialog_messages(project_id=project_id)
        dlg_tok, dlg_cost = self.store.sum_dialog_usage_by_task(project_id=project_id).get((project_id, task_key), (0, 0.0))

        if not runs:
            bid = prof.tracker.board_id if prof is not None else ""
            bq = self.store.get_board_queue_item(bid, task_key) if bid else None
            it_row = (
                self.store.find_internal_task_by_key(task_key, project_id=project_id)
                if hasattr(self.store, "find_internal_task_by_key")
                else None
            )
            if bq is None and it_row is None:
                raise NotFoundError(f"task not found: {project_id}/{task_key}")
            if bq is None and it_row is not None:
                bid = str(it_row["board_id"])
                bq = {
                    "board_id": bid,
                    "task_key": task_key,
                    "title": str(it_row.get("title") or ""),
                    "status": str(it_row.get("board_status") or ""),
                    "ticket_url": str(it_row.get("ticket_url") or ""),
                    "task_type": str(it_row.get("task_type") or ""),
                    "work_type": str(it_row.get("work_type") or ""),
                    "synced_at": str(it_row.get("synced_at") or it_row.get("updated_at") or ""),
                }
            assert bq is not None
            b_ctrls = self.store.get_queue_controls_for_board(bid)
            ctrl = b_ctrls.get(task_key) or {}
            is_held = bool(ctrl.get("held"))
            _, pos_map = self._compute_board_queue_order(bid, b_ctrls, extra_queued_keys=[task_key])
            ist = str(it_row.get("stage") or "") if it_row is not None else ""
            eff_st = "held" if is_held else (ist if ist in ("ready", "deferred", "done", "needs_attention", "in_progress", "in_review", "fixing", "ready_to_merge") else ("ready" if str(bq.get("status") or "").strip().lower() == "в очереди" else "queued"))
            u_group = (
                "done"
                if eff_st == "done"
                else "problem"
                if eff_st == "needs_attention"
                else "active"
                if eff_st in ("in_progress", "in_review", "fixing")
                else "attention"
                if eff_st == "ready_to_merge"
                else "queued"
            )
            eff_wt = str((it_row.get("work_type") if it_row else "") or bq.get("work_type") or bq.get("task_type") or "").lower()
            eff_tt = str((it_row.get("task_type") if it_row else "") or bq.get("task_type") or "")
            simple_st_u = ist if (ist and not is_held) else canonical_task_status(eff_st, board_status=str(bq.get("status") or ""))
            return {
                "task": {
                    "project_id": project_id,
                    "board_id": bid,
                    "tracker_type": prof.tracker.type if prof is not None else "",
                    "task_key": task_key,
                    "task_title": str(bq.get("title") or ""),
                    "ticket_url": str(bq.get("ticket_url") or ""),
                    "latest_run_id": "",
                    "task_version": 0,
                    "work_type": eff_wt,
                    "work_type_label": format_work_type_label(eff_wt, eff_tt),
                    "complexity": "",
                    "status": eff_st,
                    "last_run_status": "",
                    "effective_status": eff_st,
                    "simple_status": simple_st_u,
                    "status_reason": format_status_reason(
                        simple_status=simple_st_u,
                        effective_status=eff_st,
                        work_type=eff_wt,
                    ),
                    "board_status": str(bq.get("status") or ""),
                    "board_synced_at": str(bq.get("synced_at") or ""),
                    "status_group": u_group,
                    "blocked_by": [],
                    "current_stage": "",
                    "current_stage_state": "",
                    "attempts_count": 0,
                    "total_cost_usd": round(dlg_cost, 6),
                    "total_tokens": dlg_tok,
                    "total_duration_seconds": 0.0,
                    "latest_duration_seconds": 0.0,
                    "dialog_cost_usd": round(dlg_cost, 6),
                    "dialog_tokens": dlg_tok,
                    "latest_cost_usd": 0.0,
                    "branch": "",
                    "pr_urls": {},
                    "human_summary": "Ожидает запуска в очереди" if not is_held else "Исключена из автозапуска (не брать)",
                    "updated_at": str(bq.get("synced_at") or ""),
                    "quarantined": False,
                    "messages_count": int(msg_counts.get((project_id, task_key), 0)),
                    "pending_approval": None,
                    "workspace_root": workspace_root,
                    "project_repos": project_repos,
                    "queue_priority": int(ctrl.get("priority") or 0),
                    "queue_position": pos_map.get(task_key) if (not is_held and eff_st in ("queued", "ready")) else None,
                    "held": is_held,
                    "hold_reason": str(ctrl.get("reason") or ""),
                },
                "latest_run": None,
                "attempts": [],
                "pending_approval": None,
                "quarantined": False,
            }

        run_durations = self.store.resolve_run_durations(runs)
        total_cost = 0.0
        total_tokens = 0
        total_duration = 0.0
        title = ""
        ticket_url = ""
        for r in runs:
            r["human_summary"] = format_run_summary(r)
            dur_s, is_est = run_durations.get(str(r["run_id"]), (0.0, False))
            r["duration_seconds"] = dur_s
            r["duration_estimated"] = is_est
            total_cost += float(r.get("cost_usd") or 0.0)
            total_tokens += int(r.get("tokens_used") or 0)
            total_duration += dur_s
            if not title and r.get("task_title"):
                title = str(r["task_title"])
            if not ticket_url and r.get("ticket_url"):
                ticket_url = str(r["ticket_url"])

        latest = dict(runs[0])
        latest_events = self.store.list_events(run_id=str(latest["run_id"]), limit=100)
        latest["events"] = latest_events

        pending_ap: dict[str, Any] | None = None
        hist_ap_title = ""
        for ap in self.list_approvals(auth, status=None):
            same_task = str(ap.get("run_id") or "") == str(latest["run_id"]) or (
                str(ap.get("project_id") or "") == project_id and str(ap.get("task_key") or "") == task_key
            )
            if not same_task:
                continue
            if not hist_ap_title and ap.get("task_title"):
                hist_ap_title = str(ap["task_title"])
            if ap.get("status") == "pending" and pending_ap is None:
                pending_ap = self._compact_approval(ap)

        if not title and pending_ap and pending_ap.get("task_title"):
            title = str(pending_ap["task_title"])
        if not title and hist_ap_title:
            title = hist_ap_title
        if not title:
            title = _extract_fallback_title(str(latest.get("summary") or ""))

        quarantined = False
        rs = self.receipt_stores.get(project_id)
        if rs is not None:
            try:
                quarantined = rs.is_quarantined(task_key)
            except ValueError:
                quarantined = False

        current_stage = str(latest_events[0]["stage"]) if (latest.get("status") == "running" and latest_events) else ""
        current_stage_state = (
            str(latest_events[0]["state"]) if (latest.get("status") == "running" and latest_events) else ""
        )
        board_status = str(latest.get("board_status") or "")
        bid = str(latest.get("board_id") or "") or (prof.tracker.board_id if prof is not None else "")
        b_ctrls = self.store.get_queue_controls_for_board(bid) if bid else {}
        ctrl = b_ctrls.get(task_key) or {}
        is_held = bool(ctrl.get("held"))
        blockers = [
            {
                "dep_id": str(dep.get("dep_id") or ""),
                "blocker_key": str(dep.get("blocker_key") or ""),
                "label": _format_blocker_label(str(dep.get("blocker_key") or "")),
                "badge": _format_blocker_badge(str(dep.get("reason") or ""), _format_blocker_label(str(dep.get("blocker_key") or ""))),
                "reason": str(dep.get("reason") or ""),
            }
            for dep in self.store.list_dependencies(status="waiting", project_id=project_id)
            if str(dep.get("blocked_key") or "") == task_key
        ]
        eff_status, status_group = self.resolve_effective_task_state(
            project_id=project_id,
            last_run_status=str(latest.get("status") or ""),
            board_status=board_status,
            has_pending_approval=pending_ap is not None,
            held=is_held,
            waiting_blockers=[b["label"] for b in blockers],
        )
        it_row = (
            self.store.get_internal_task(bid, task_key)
            if (bid and hasattr(self.store, "get_internal_task"))
            else None
        )
        rs_det = self.receipt_stores.get(project_id)
        is_det_quarantined = bool(rs_det is not None and rs_det.is_quarantined(task_key))
        if it_row is not None and not is_held and not blockers and pending_ap is None:
            ist = str(it_row.get("stage") or "")
            last_st = str(latest.get("status") or "")
            if ist == "ready" and status_group != "active":
                if is_det_quarantined:
                    eff_status, status_group = "quarantined", "problem"
                else:
                    eff_status, status_group = "ready", "queued"
            elif ist == "unlabeled" and status_group != "active":
                eff_status, status_group = "queued", "queued"
            elif ist == "needs_attention" and status_group != "active":
                eff_status, status_group = (last_st if last_st in _PROBLEM_STATUSES else "needs_attention"), "problem"
            elif ist == "deferred" and status_group != "active":
                eff_status, status_group = "deferred", "queued"
            elif ist == "done":
                eff_status, status_group = (
                    last_st if last_st in ("merged", "done", "already_done", "obsolete") else "closed_externally"
                ), "done"
        q_pos: int | None = None
        if eff_status in ("queued", "ready") and bid:
            _, pos_map = self._compute_board_queue_order(bid, b_ctrls, extra_queued_keys=[task_key])
            q_pos = pos_map.get(task_key)

        det_wt = str(latest.get("work_type") or "")
        det_simple = canonical_task_status(
            eff_status,
            board_status=board_status,
            has_pending_approval=bool(pending_ap),
        )
        det_gate_reason = ""
        if det_simple == "ready_to_merge":
            for ev_row in latest_events:
                if ev_row.get("stage") == "auto_merge":
                    raw_ev_det2 = ev_row.get("details")
                    ev_det2: dict[str, Any] = raw_ev_det2 if isinstance(raw_ev_det2, dict) else {}
                    if ev_det2.get("eligible") is False:
                        det_gate_reason = str(ev_det2.get("reason") or "")
                        break
        det_delivery_events = (
            self.store.get_delivery_events_for_runs([str(latest["run_id"])]).get(str(latest["run_id"]), [])
            if hasattr(self.store, "get_delivery_events_for_runs")
            else []
        )
        det_ui_pending = False
        if (
            prof is not None
            and str(latest.get("status") or "") == "merged"
            and prof.autonomy.ui_post_merge_cmd
            and prof.autonomy.ui_path_patterns
            and self.store.get_flag(f"supervisor:ui_post_merge:{latest['run_id']}") is None
        ):
            full_latest = self.store.get_run(str(latest["run_id"]))
            diff_files_det = [
                ln[6:].strip()
                for ln in str((full_latest or {}).get("diff_text") or "").splitlines()
                if ln.startswith("+++ b/") and ln[6:].strip() != "/dev/null"
            ]
            det_ui_pending = bool(match_ui_files(diff_files_det, prof.autonomy.ui_path_patterns))
        det_delivery_st = build_delivery_status(
            events=det_delivery_events,
            run_status=str(latest.get("status") or ""),
            simple_status=det_simple,
            pr_urls=latest.get("pr_urls") or {},
            expected_post_merge_windows=prof.autonomy.post_merge_check_delays_min if prof is not None else (),
            stage_verify_enabled=bool(prof.autonomy.stage_verify_cmd) if prof is not None else False,
            post_merge_enabled=bool(prof.autonomy.post_merge_check_cmd) if prof is not None else False,
            ui_verify_enabled=(
                bool(prof.autonomy.ui_stage_verify_cmd or prof.autonomy.ui_post_merge_cmd)
                if prof is not None
                else False
            ),
            ui_verify_pending=det_ui_pending,
            auto_merge_mode=prof.autonomy.auto_merge if prof is not None else "off",
            auto_merge_paused=bool(self.store.get_flag(f"auto_merge_paused:{project_id}")),
        )
        if not det_gate_reason and det_delivery_st is not None:
            det_gate_reason = str(det_delivery_st.get("gate_reason") or "")
        return {
            "task": {
                "project_id": project_id,
                "board_id": bid,
                "tracker_type": prof.tracker.type if prof is not None else "",
                "task_key": task_key,
                "task_title": title,
                "ticket_url": ticket_url,
                "latest_run_id": str(latest["run_id"]),
                "task_version": int(latest.get("task_version") or 0),
                "work_type": det_wt,
                "work_type_label": format_work_type_label(det_wt),
                "complexity": str(latest.get("complexity") or ""),
                "status": str(latest.get("status") or ""),
                "last_run_status": str(latest.get("status") or ""),
                "effective_status": eff_status,
                "simple_status": det_simple,
                "delivery_status": det_delivery_st,
                "status_reason": format_status_reason(
                    simple_status=det_simple,
                    effective_status=eff_status,
                    last_run_status=str(latest.get("status") or ""),
                    work_type=det_wt,
                    summary=str(latest.get("summary") or ""),
                    gate_reason=det_gate_reason,
                ),
                "board_status": board_status,
                "board_synced_at": str(latest.get("board_synced_at") or ""),
                "status_group": status_group,
                "blocked_by": blockers,
                "current_stage": current_stage,
                "current_stage_state": current_stage_state,
                "attempts_count": len(runs),
                "total_cost_usd": round(total_cost + dlg_cost, 6),
                "total_tokens": total_tokens + dlg_tok,
                "total_duration_seconds": round(total_duration, 1),
                "latest_duration_seconds": round(float(latest.get("duration_seconds") or 0.0), 1),
                "dialog_cost_usd": round(dlg_cost, 6),
                "dialog_tokens": dlg_tok,
                "latest_cost_usd": round(float(latest.get("cost_usd") or 0.0), 6),
                "branch": str(latest.get("branch") or ""),
                "pr_urls": latest.get("pr_urls") or {},
                "human_summary": str(latest.get("human_summary") or ""),
                "updated_at": str(latest.get("updated_at") or ""),
                "quarantined": quarantined,
                "messages_count": int(msg_counts.get((project_id, task_key), 0)),
                "pending_approval": pending_ap,
                "workspace_root": workspace_root,
                "project_repos": project_repos,
                "queue_priority": int(ctrl.get("priority") or 0),
                "queue_position": q_pos,
                "held": is_held,
                "hold_reason": str(ctrl.get("reason") or ""),
                "live_session": self._active_live_session_for_task(project_id, task_key),
            },
            "latest_run": latest,
            "attempts": runs,
            "pending_approval": pending_ap,
            "quarantined": quarantined,
            "live_session": self._active_live_session_for_task(project_id, task_key),
        }

    def unblock_task(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Release quarantine, clear waiting blockers/hold, and move task back to TODO."""
        self._require_scope(auth, "control")
        prof = self.profiles.get(project_id)
        if prof is None:
            raise NotFoundError(f"unknown project_id: {project_id}")

        def _do() -> dict[str, Any]:
            bid = prof.tracker.board_id
            released_q = False
            rs = self.receipt_stores.get(project_id)
            if rs is not None:
                try:
                    released_q = rs.release_quarantine(task_key)
                except ValueError:
                    released_q = False
            self.store.upsert_task_queue_control(
                board_id=bid,
                task_key=task_key,
                project_id=project_id,
                held=False,
                reason="",
                updated_by=auth.actor,
            )
            cleared_deps: list[str] = []
            for dep in self.store.list_dependencies(status="waiting", project_id=project_id):
                if str(dep.get("blocked_key") or "") == task_key:
                    self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                    cleared_deps.append(str(dep["blocker_key"]))

            resolved_approvals: list[str] = []
            for ap in self.store.list_approvals(status="pending"):
                if str(ap.get("project_id") or "") != project_id:
                    continue
                if str(ap.get("kind") or "") not in (
                    "covered_by_open_pr",
                    "open_pr_overlap",
                    "duplicate_ticket",
                    "in_flight_overlap",
                ):
                    continue
                raw_ap_payload = ap.get("payload")
                ap_payload: dict[str, Any] = raw_ap_payload if isinstance(raw_ap_payload, dict) else {}
                if str(ap_payload.get("task_key") or "").strip() != task_key:
                    continue
                ap_id = str(ap["approval_id"])
                self.store.decide_approval(ap_id, "approved", auth.actor)
                resolved_approvals.append(ap_id)
                ap_run = self.store.get_run(str(ap.get("run_id") or ""))
                if ap_run is not None and ap_run.get("status") == "awaiting_approval":
                    self.store.upsert_run(
                        run_id=str(ap_run["run_id"]),
                        project_id=str(ap_run["project_id"]),
                        board_id=str(ap_run["board_id"]),
                        task_key=str(ap_run["task_key"]),
                        task_version=int(ap_run.get("task_version") or 1),
                        work_type=str(ap_run.get("work_type") or "bug"),
                        complexity=str(ap_run.get("complexity") or "low"),
                        status="approved",
                        branch=str(ap_run.get("branch") or ""),
                        repos=ap_run.get("repos") or {},
                        pr_urls=ap_run.get("pr_urls") or {},
                        diff_text=str(ap_run.get("diff_text") or ""),
                        summary=f"Unblocked by {auth.actor}",
                        tokens_used=int(ap_run.get("tokens_used") or 0),
                        cost_usd=float(ap_run.get("cost_usd") or 0.0),
                        is_backlog=bool(ap_run.get("is_backlog")),
                    )

            if hasattr(self.store, "set_internal_task_stage"):
                self.store.set_internal_task_stage(bid, task_key, "ready", project_id=project_id)
            if hasattr(self.store, "delete_flag"):
                self.store.delete_flag(f"classifier_skip:{bid}:{task_key}")
                self.store.delete_flag(f"infra_backoff:{project_id}:{task_key}")
            moved = True
            queued_outbox = False
            self.store.sync_task_board_state(project_id, task_key, board_status=prof.tracker.todo)
            self.journal.emit(
                str(uuid4()),
                "task_unblock",
                "confirmed",
                {
                    "actor": auth.actor,
                    "released_quarantine": released_q,
                    "cleared_deps": cleared_deps,
                    "resolved_approvals": resolved_approvals,
                    "moved_to": prof.tracker.todo,
                    "queued_outbox": queued_outbox,
                },
                project_id=project_id,
                task_key=task_key,
            )
            return {
                "unblocked": True,
                "project_id": project_id,
                "task_key": task_key,
                "released_quarantine": released_q,
                "cleared_deps": cleared_deps,
                "resolved_approvals": resolved_approvals,
                "board_status": prof.tracker.todo,
                "moved": moved,
                "queued_outbox": queued_outbox,
            }

        return self._run_idempotent(f"task_unblock:{project_id}:{task_key}", idempotency_key, _do)

    def set_task_queue(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        action: str = "",
        priority: int | None = None,
        held: bool | None = None,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Reorder a task in the board queue or toggle per-task execution hold."""
        self._require_scope(auth, "control")
        prof = self.profiles.get(project_id)
        bid = prof.tracker.board_id if prof is not None else ""
        if not bid:
            runs = self.store.list_runs_for_task(project_id, task_key, limit=1)
            if runs:
                bid = str(runs[0].get("board_id") or "")
        if not bid:
            raise NotFoundError(f"project or board not found for {project_id}/{task_key}")

        act = str(action or "").strip().lower()
        valid_actions = ("", "top", "up", "down", "bottom", "reset", "hold", "unhold", "close")
        if act not in valid_actions:
            raise ValueError(f"unsupported queue action: {act!r}")
        if not act and priority is None and held is None:
            raise ValueError("provide action, priority, or held")

        def _do() -> dict[str, Any]:
            if act == "close":
                it_cur = (
                    self.store.get_internal_task(bid, task_key)
                    if hasattr(self.store, "get_internal_task")
                    else None
                )
                if it_cur is None and hasattr(self.store, "find_internal_task_by_key"):
                    it_cur = self.store.find_internal_task_by_key(task_key, project_id=project_id)
                target_bid = str(it_cur.get("board_id") or bid) if it_cur is not None else bid
                tcfg = (
                    next((t for t in prof.all_trackers if t.board_id == target_bid), prof.tracker)
                    if prof is not None
                    else None
                )
                done_col = str(tcfg.done or "DONE") if tcfg is not None else "DONE"
                adapter = None
                if self.tracker_lookup is not None:
                    adapter = self.tracker_lookup(target_bid) or self.tracker_lookup(project_id)
                external_closed = False
                queued_outbox = False
                if adapter is not None:
                    idem_tr = f"close-task-{project_id}-{task_key}-{idempotency_key or uuid4().hex[:8]}"
                    external_closed = safe_transition(
                        self.store,
                        adapter,
                        project_id=project_id,
                        board_id=target_bid,
                        task=None,
                        task_key=task_key,
                        target_column=done_col,
                        idempotency_key=idem_tr,
                    )
                    queued_outbox = not external_closed
                ctrl_c = self.store.upsert_task_queue_control(
                    board_id=target_bid,
                    task_key=task_key,
                    project_id=project_id,
                    held=False,
                    reason="",
                    updated_by=auth.actor,
                )
                if target_bid != bid:
                    self.store.upsert_task_queue_control(
                        board_id=bid,
                        task_key=task_key,
                        project_id=project_id,
                        held=False,
                        reason="",
                        updated_by=auth.actor,
                    )
                if hasattr(self.store, "set_internal_task_stage"):
                    seed_title: str | None = None
                    seed_wt: str | None = None
                    if it_cur is None:
                        bq_cur = self.store.get_board_queue_item(target_bid, task_key)
                        runs_cur = self.store.list_runs_for_task(project_id, task_key, limit=1)
                        latest_cur = runs_cur[0] if runs_cur else None
                        seed_title = (
                            str((latest_cur.get("task_title") if latest_cur else "") or (bq_cur.get("title") if bq_cur else "") or "")
                            or None
                        )
                        seed_wt = (
                            str((latest_cur.get("work_type") if latest_cur else "") or (bq_cur.get("work_type") if bq_cur else "") or "")
                            or None
                        )
                    self.store.set_internal_task_stage(
                        target_bid,
                        task_key,
                        "done",
                        project_id=project_id,
                        title=seed_title,
                        work_type=seed_wt,
                        board_status=done_col,
                    )
                if hasattr(self.store, "delete_board_queue_item"):
                    self.store.delete_board_queue_item(target_bid, task_key)
                    if target_bid != bid:
                        self.store.delete_board_queue_item(bid, task_key)
                self.store.sync_task_board_state(project_id, task_key, board_status=done_col)
                for ap in self.store.list_approvals(status="pending"):
                    if str(ap.get("project_id") or "") != project_id:
                        continue
                    raw_ap_p = ap.get("payload")
                    ap_payload: dict[str, Any] = raw_ap_p if isinstance(raw_ap_p, dict) else {}
                    ap_run = self.store.get_run(str(ap.get("run_id") or "")) if ap.get("run_id") else None
                    ap_tk = str(ap_payload.get("task_key") or (ap_run.get("task_key") if ap_run else "") or "").strip()
                    if ap_tk == task_key:
                        self.store.decide_approval(str(ap["approval_id"]), "rejected", auth.actor)
                for dep in self.store.list_dependencies(status="waiting", project_id=project_id):
                    if str(dep.get("blocked_key") or "") == task_key:
                        self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                if hasattr(self.store, "delete_flag"):
                    self.store.delete_flag(f"classifier_skip:{target_bid}:{task_key}")
                    if target_bid != bid:
                        self.store.delete_flag(f"classifier_skip:{bid}:{task_key}")
                    self.store.delete_flag(f"infra_backoff:{project_id}:{task_key}")
                self.journal.emit(
                    str(uuid4()),
                    "task_closed",
                    "deferred" if queued_outbox else "confirmed",
                    {
                        "board_id": target_bid,
                        "task_key": task_key,
                        "board_status": done_col,
                        "external_closed": external_closed,
                        "queued_outbox": queued_outbox,
                        "actor": auth.actor,
                    },
                    project_id=project_id,
                    task_key=task_key,
                )
                return {
                    "project_id": project_id,
                    "board_id": target_bid,
                    "task_key": task_key,
                    "control": ctrl_c,
                    "queue_position": None,
                    "closed": True,
                    "board_status": done_col,
                    "external_closed": external_closed,
                    "queued_outbox": queued_outbox,
                }

            b_ctrls = self.store.get_queue_controls_for_board(bid)
            cur = b_ctrls.get(task_key) or {}
            next_prio = priority
            next_held = held

            if act == "hold":
                next_held = True
            elif act == "unhold":
                next_held = False
            elif act == "reset":
                next_prio = 0
            elif act in ("top", "bottom", "up", "down"):
                all_waiting = self.store.list_dependencies(status="waiting")
                my_blockers = [
                    d for d in all_waiting
                    if str(d.get("project_id") or "") == project_id and str(d.get("blocked_key") or "") == task_key
                ]
                if my_blockers and act in ("top", "up"):
                    lbl = _format_blocker_label(str(my_blockers[0].get("blocker_key") or ""))
                    raise ValueError(
                        f"Нельзя поставить {task_key} выше блокера {lbl} — сначала должна выполниться {lbl}"
                    )
                ordered, _ = self._compute_board_queue_order(bid, b_ctrls, extra_queued_keys=[task_key])
                all_prios = [int((b_ctrls.get(k) or {}).get("priority") or 0) for k in ordered]
                my_dependents = [
                    str(d.get("blocked_key") or "")
                    for d in all_waiting
                    if str(d.get("board_id") or "") == bid
                    and str(d.get("blocker_key") or "") == task_key
                    and str(d.get("blocked_key") or "") in ordered
                ]
                if my_dependents and act in ("bottom", "down"):
                    target_dep = my_dependents[0]
                    if act == "bottom":
                        raise ValueError(
                            f"Нельзя опустить {task_key} ниже зависимой задачи {target_dep} — сначала должна выполниться {task_key}"
                        )
                    if task_key in ordered:
                        cur_i = ordered.index(task_key)
                        if cur_i + 1 < len(ordered) and ordered[cur_i + 1] in my_dependents:
                            raise ValueError(
                                f"Нельзя опустить {task_key} ниже зависимой задачи {ordered[cur_i + 1]} — сначала должна выполниться {task_key}"
                            )
                if act == "top":
                    hi = max(all_prios, default=0)
                    next_prio = min(1000, max(hi + 10, 10))
                elif act == "bottom":
                    lo = min(all_prios, default=0)
                    next_prio = max(-1000, min(lo - 10, -10))
                elif act in ("up", "down"):
                    if task_key not in ordered:
                        ordered.append(task_key)
                    idx = ordered.index(task_key)
                    target_idx = max(0, idx - 1) if act == "up" else min(len(ordered) - 1, idx + 1)
                    if target_idx != idx:
                        ordered[idx], ordered[target_idx] = ordered[target_idx], ordered[idx]
                        n = len(ordered)
                        for i, k in enumerate(ordered):
                            stepped = max(-1000, min(1000, (n - i) * 10))
                            if k == task_key:
                                next_prio = stepped
                            else:
                                self.store.upsert_task_queue_control(
                                    board_id=bid,
                                    task_key=k,
                                    project_id=str((b_ctrls.get(k) or {}).get("project_id") or project_id),
                                    priority=stepped,
                                    updated_by=auth.actor,
                                )
                    else:
                        next_prio = int(cur.get("priority") or 0)
            elif priority is not None:
                all_waiting = self.store.list_dependencies(status="waiting")
                for d in all_waiting:
                    if str(d.get("project_id") or "") == project_id and str(d.get("blocked_key") or "") == task_key:
                        blkr = str(d.get("blocker_key") or "")
                        blkr_prio = int((b_ctrls.get(blkr) or {}).get("priority") or 0)
                        if priority > blkr_prio:
                            lbl = _format_blocker_label(blkr)
                            raise ValueError(
                                f"Нельзя задать приоритет {task_key} выше блокера {lbl} ({blkr_prio})"
                            )
                    if str(d.get("board_id") or "") == bid and str(d.get("blocker_key") or "") == task_key:
                        dep_k = str(d.get("blocked_key") or "")
                        dep_prio = int((b_ctrls.get(dep_k) or {}).get("priority") or 0)
                        if priority < dep_prio:
                            raise ValueError(
                                f"Нельзя задать приоритет {task_key} ниже зависимой задачи {dep_k} ({dep_prio})"
                            )

            ctrl = self.store.upsert_task_queue_control(
                board_id=bid,
                task_key=task_key,
                project_id=project_id,
                priority=next_prio,
                held=next_held,
                reason=reason,
                updated_by=auth.actor,
            )
            if act == "unhold" or next_held is False:
                if hasattr(self.store, "set_internal_task_stage"):
                    it_cur = (
                        self.store.get_internal_task(bid, task_key)
                        if hasattr(self.store, "get_internal_task")
                        else None
                    )
                    if it_cur is None and hasattr(self.store, "find_internal_task_by_key"):
                        it_cur = self.store.find_internal_task_by_key(task_key, project_id=project_id)
                    if it_cur is not None:
                        it_bid = str(it_cur.get("board_id") or bid)
                        if str(it_cur.get("stage") or "") in ("deferred", "needs_attention", "unlabeled", ""):
                            self.store.set_internal_task_stage(it_bid, task_key, "ready", project_id=project_id)
                        if it_bid != bid and hasattr(self.store, "delete_flag"):
                            self.store.delete_flag(f"classifier_skip:{it_bid}:{task_key}")
                    else:
                        bq_cur = self.store.get_board_queue_item(bid, task_key)
                        runs_cur = self.store.list_runs_for_task(project_id, task_key, limit=1)
                        latest_cur = runs_cur[0] if runs_cur else None
                        bq_deferred = bool(bq_cur and str(bq_cur.get("status") or "").strip().lower() == "отложено")
                        run_deferred = bool(latest_cur and str(latest_cur.get("status") or "") == "deferred")
                        if bq_deferred or run_deferred:
                            seed_title = str(
                                (latest_cur.get("task_title") if latest_cur else "")
                                or (bq_cur.get("title") if bq_cur else "")
                                or ""
                            ) or None
                            seed_wt = str(
                                (latest_cur.get("work_type") if latest_cur else "")
                                or (bq_cur.get("work_type") if bq_cur else "")
                                or ""
                            ) or None
                            self.store.set_internal_task_stage(
                                bid,
                                task_key,
                                "ready",
                                project_id=project_id,
                                title=seed_title,
                                work_type=seed_wt,
                            )
                if hasattr(self.store, "delete_flag"):
                    self.store.delete_flag(f"classifier_skip:{bid}:{task_key}")
                    self.store.delete_flag(f"infra_backoff:{project_id}:{task_key}")
            refreshed = self.store.get_queue_controls_for_board(bid)
            _, pos_map = self._compute_board_queue_order(bid, refreshed, extra_queued_keys=[task_key])
            new_pos = None if ctrl["held"] else pos_map.get(task_key)
            self.journal.emit(
                str(uuid4()),
                "task_queue_updated",
                "confirmed",
                {
                    "board_id": bid,
                    "task_key": task_key,
                    "action": act or "explicit",
                    "priority": ctrl["priority"],
                    "held": ctrl["held"],
                    "queue_position": new_pos,
                    "actor": auth.actor,
                },
                project_id=project_id,
                task_key=task_key,
            )
            return {
                "project_id": project_id,
                "board_id": bid,
                "task_key": task_key,
                "control": ctrl,
                "queue_position": new_pos,
            }

        return self._run_idempotent(f"task_queue:{project_id}:{task_key}:{act}", idempotency_key, _do)

    def get_statistics(
        self,
        auth: AuthContext,
        *,
        period: str = "7d",
        project_id: str | None = None,
        include_zero_cost_runs: bool = True,
    ) -> dict[str, Any]:
        self._require_scope(auth, "read")
        p_norm = (period or "7d").strip().lower()
        today_dt = datetime.now(timezone.utc).date()
        since_day: str | None
        if p_norm == "today":
            since_day = today_dt.strftime("%Y-%m-%d")
        elif p_norm == "7d":
            since_day = (today_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        elif p_norm == "30d":
            since_day = (today_dt - timedelta(days=29)).strftime("%Y-%m-%d")
        elif p_norm == "all":
            since_day = None
        else:
            raise ValueError("period must be one of: today, 7d, 30d, all")

        data = self.store.get_statistics(
            since_day=since_day,
            project_id=project_id or None,
            include_zero_cost_runs=include_zero_cost_runs,
        )
        for row in data["by_project"]:
            prof = self.profiles.get(str(row["project_id"]))
            if prof is not None:
                eff = self.budgets.effective_policy(prof.id, prof.budgets)
                row["daily_limit_usd"] = eff.daily_cost_usd
        data["period"] = p_norm
        data["since_day"] = since_day or ""
        data["project_id"] = project_id or ""
        return data

    def get_cost_analytics(
        self,
        auth: AuthContext,
        *,
        period: str = "7d",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        return self.get_statistics(auth, period=period, project_id=project_id, include_zero_cost_runs=False)

    def update_project_limits(
        self,
        auth: AuthContext,
        project_id: str,
        *,
        limits: dict[str, Any] | None = None,
        reset: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if project_id not in self.profiles:
            raise NotFoundError(f"project not found: {project_id}")

        def _do() -> dict[str, Any]:
            if reset:
                self.budgets.reset_project_limit_overrides(project_id)
                applied: dict[str, int | float] = {}
            else:
                applied = self.budgets.set_project_limit_overrides(project_id, limits or {})
            self.journal.emit(
                str(uuid4()),
                "project_limits_update",
                "confirmed",
                {"project_id": project_id, "actor": auth.actor, "reset": reset, "overrides": applied},
                project_id=project_id,
            )
            return {
                "ok": True,
                "project": self.get_project_detail(auth, project_id),
            }

        return self._run_idempotent(f"limits:{project_id}", idempotency_key, _do)

    def sync_task_status(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if not self.store.list_runs_for_task(project_id, task_key, limit=1):
            raise NotFoundError(f"task not found: {project_id}/{task_key}")

        def _do() -> dict[str, Any]:
            sync_result: dict[str, Any] = {"synced": False}
            if self.task_sync_handler is not None:
                sync_result = self.task_sync_handler(project_id, task_key)
            detail = self.get_task_detail(auth, project_id, task_key)
            return {"ok": True, "sync": sync_result, **detail}

        return self._run_idempotent(f"task_sync:{project_id}:{task_key}", idempotency_key, _do)

    def _run_dialog_chat(
        self,
        *,
        project_id: str,
        run_id: str,
        prompt: str,
    ) -> str:
        if self.router is None:
            raise ValueError("LLM router is not configured on control server (pass --models)")
        prof = self.profiles.get(project_id)
        if prof is not None and hasattr(self.router, "select_triage_tier"):
            try:
                tier = self.router.select_triage_tier(prof.models)
            except Exception:
                tier = next(iter(self.router.catalog.tiers.values()))
        else:
            tiers_map = getattr(self.router.catalog, "tiers", {})
            if not tiers_map:
                raise ValueError("no model tiers configured in models catalog")
            tier = next(iter(tiers_map.values()))
        if prof is not None:
            base_pol = prof.budgets
            eff_pol = self.budgets.effective_policy(project_id, base_pol)
        elif project_id == PANEL_DIALOG_PROJECT_ID:
            gl = self.budgets.global_limits
            eff_pol = BudgetPolicy(
                daily_cost_usd=gl.daily_cost_usd,
                daily_tokens=gl.daily_tokens,
                max_cost_usd_per_task=gl.daily_cost_usd,
                max_tokens_per_task=gl.daily_tokens,
            )
        else:
            eff_pol = self.budgets.effective_policy(project_id, BudgetPolicy())
        # Enforce project & global daily caps while still allowing Q&A on a task that hit its per-task limit
        budget_policy = BudgetPolicy(
            daily_cost_usd=eff_pol.daily_cost_usd,
            daily_tokens=eff_pol.daily_tokens,
            max_cost_usd_per_task=max(eff_pol.max_cost_usd_per_task, eff_pol.daily_cost_usd),
            max_tokens_per_task=max(eff_pol.max_tokens_per_task, eff_pol.daily_tokens),
        )
        schema = {
            "type": "object",
            "required": ["reply"],
            "properties": {"reply": {"type": "string"}},
            "additionalProperties": False,
        }
        try:
            result, _cost = self.router.invoke(
                project_id=project_id,
                run_id=run_id,
                tier=tier,
                budget_policy=budget_policy,
                prompt=prompt,
                schema=schema,
                allow_project_paused=True,
                stage="dialog_chat",
            )
        except Exception as exc:
            raise ValueError(f"LLM chat failed: {redact_text(str(exc))[:240]}") from exc
        reply_obj = getattr(result, "reply", None)
        if isinstance(reply_obj, dict):
            reply = str(reply_obj.get("reply") or "").strip()
        else:
            reply = str(reply_obj or "").strip()
        if not reply:
            raise ValueError("empty reply from LLM")
        return redact_text(reply)[:4000]

    def list_task_messages(self, auth: AuthContext, project_id: str, task_key: str, *, limit: int = 100) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        if not self.store.list_runs_for_task(project_id, task_key, limit=1):
            prof = self.profiles.get(project_id)
            bq = self.store.get_board_queue_item(prof.tracker.board_id, task_key) if prof is not None else None
            if bq is None:
                raise NotFoundError(f"task not found: {project_id}/{task_key}")
        return self.store.list_dialog_messages(project_id, task_key, limit=limit)

    def post_task_message(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        text: str,
        mode: str = "note",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if mode not in ("chat", "note", "note_and_requeue"):
            raise ValueError("mode must be one of: chat, note, note_and_requeue")
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("message text cannot be empty")
        if contains_secrets(raw):
            raise ValueError("message rejected due to raw secrets or credentials")
        detail = self.get_task_detail(auth, project_id, task_key)

        def _do() -> dict[str, Any]:
            latest_run_id = str(detail["task"]["latest_run_id"])
            clean_text = redact_text(raw)[:4000]
            tracker_result: dict[str, Any] = {}
            synced = False
            requeued = False
            quarantine_released = False

            if mode in ("note", "note_and_requeue"):
                requeue = mode == "note_and_requeue"
                if requeue:
                    rs = self.receipt_stores.get(project_id)
                    if rs is not None:
                        try:
                            quarantine_released = rs.release_quarantine(task_key)
                        except ValueError:
                            quarantine_released = False
                    if hasattr(self.store, "set_internal_task_stage"):
                        t_bid = str(detail["task"].get("board_id") or "")
                        if t_bid:
                            self.store.set_internal_task_stage(t_bid, task_key, "ready", project_id=project_id)
                            requeued = True
                if self.task_comment_handler is not None:
                    tracker_result = self.task_comment_handler(project_id, task_key, clean_text, requeue)
                    synced = bool(tracker_result.get("commented"))
                    requeued = requeued or bool(tracker_result.get("requeued"))
                    if requeued and tracker_result.get("board_status"):
                        self.store.sync_task_board_state(
                            project_id, task_key, board_status=str(tracker_result["board_status"])
                        )

            op_msg = self.store.add_dialog_message(
                message_id=str(uuid4()),
                project_id=project_id,
                task_key=task_key,
                run_id=latest_run_id,
                role="operator",
                author=auth.actor,
                mode=mode,
                content=clean_text,
                synced_to_tracker=synced,
            )

            ai_msg: dict[str, Any] | None = None
            if mode == "chat":
                task_info = detail["task"]
                latest_run_obj = detail.get("latest_run") or {}
                events = latest_run_obj.get("events") or []
                ev_lines = [
                    f"- {(e.get('occurred_at') or '')[11:19]} {e.get('stage')}:{e.get('state')} "
                    f"{redact_text(str((e.get('details') or {}).get('summary') or (e.get('details') or {}).get('error') or ''))[:180]}"
                    for e in events[:12]
                ]
                hist = self.store.list_dialog_messages(project_id, task_key, limit=12)
                hist_lines = [f"[{m['role']}]: {m['content']}" for m in hist[-10:]]
                full_run = self.store.get_run(latest_run_id) if latest_run_id else None
                diff_snip = redact_text(str((full_run or {}).get("diff_text") or ""))[:3000]
                prompt = (
                    "You are a concise, read-only Autofixer assistant answering an operator about one specific task. "
                    "Respond in Russian using plain language. Do not invent facts outside the provided context. "
                    'Return strictly JSON: {"reply": "<answer>"}.\n\n'
                    f"Task: {project_id}/{task_key} — {task_info.get('task_title') or '(no title)'}\n"
                    f"Effective status: {task_info.get('effective_status')} | Last run: {task_info.get('last_run_status') or '-'} "
                    f"| Board: {task_info.get('board_status') or '-'} | Attempts: {task_info.get('attempts_count')} "
                    f"| Total cost: ${task_info.get('total_cost_usd')}\n"
                    f"Branch: {task_info.get('branch') or '-'}\n"
                    f"Summary:\n{task_info.get('human_summary') or '-'}\n\n"
                    f"Recent stage events:\n" + ("\n".join(ev_lines) or "(none)") + "\n\n"
                    + (f"Diff excerpt:\n{diff_snip}\n\n" if diff_snip else "")
                    + "Dialog history:\n"
                    + "\n".join(hist_lines)
                )
                chat_run_id = latest_run_id or f"task-chat:{project_id}:{task_key}"
                reply = self._run_dialog_chat(project_id=project_id, run_id=chat_run_id, prompt=prompt)
                ai_msg = self.store.add_dialog_message(
                    message_id=str(uuid4()),
                    project_id=project_id,
                    task_key=task_key,
                    run_id=latest_run_id,
                    role="assistant",
                    author="ai",
                    mode="chat",
                    content=reply,
                    synced_to_tracker=False,
                )

            self.journal.emit(
                str(uuid4()),
                "task_dialog",
                "confirmed",
                {
                    "mode": mode,
                    "actor": auth.actor,
                    "synced_to_tracker": synced,
                    "requeued": requeued,
                    "quarantine_released": quarantine_released,
                },
                project_id=project_id,
                run_id=latest_run_id,
                task_key=task_key,
            )
            return {
                "ok": True,
                "message": op_msg,
                "reply": ai_msg,
                "tracker": tracker_result,
                "quarantine_released": quarantine_released,
                "messages": self.store.list_dialog_messages(project_id, task_key, limit=100),
            }

        return self._run_idempotent(f"task_msg:{project_id}:{task_key}:{mode}", idempotency_key, _do)

    def list_project_messages(self, auth: AuthContext, project_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        if project_id not in self.profiles:
            raise NotFoundError(f"project not found: {project_id}")
        return self.store.list_dialog_messages(project_id, "", limit=limit)

    def post_project_message(
        self,
        auth: AuthContext,
        project_id: str,
        *,
        text: str,
        mode: str = "note",
        create_ticket: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if project_id not in self.profiles:
            raise NotFoundError(f"project not found: {project_id}")
        if mode not in ("chat", "note", "intake"):
            raise ValueError("mode must be one of: chat, note, intake")
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("message text cannot be empty")
        if contains_secrets(raw):
            raise ValueError("message rejected due to raw secrets or credentials")

        def _do() -> dict[str, Any]:
            clean_text = redact_text(raw)[:4000]
            intake_result: dict[str, Any] = {}
            if mode == "intake":
                intake_result = self.submit_intake(
                    auth,
                    source="project-dialog",
                    text=clean_text,
                    project_id=project_id,
                    create_ticket=create_ticket,
                )

            op_msg = self.store.add_dialog_message(
                message_id=str(uuid4()),
                project_id=project_id,
                task_key="",
                run_id="",
                role="operator",
                author=auth.actor,
                mode=mode,
                content=clean_text,
                synced_to_tracker=bool(intake_result.get("ticket_key")),
            )

            ai_msg: dict[str, Any] | None = None
            if mode == "chat":
                pdet = self.get_project_detail(auth, project_id)
                ptasks = self.list_tasks(auth, project_id=project_id, limit=15)
                t_lines = [
                    f"- {t['task_key']} [{t['effective_status']}] ${t['total_cost_usd']}: {t.get('task_title') or ''}"
                    for t in ptasks["tasks"][:10]
                ]
                hist = self.store.list_dialog_messages(project_id, "", limit=12)
                hist_lines = [f"[{m['role']}]: {m['content']}" for m in hist[-10:]]
                prompt = (
                    "You are a concise, read-only Autofixer assistant answering an operator about one project. "
                    "Respond in Russian using plain language. Do not invent facts outside the provided context. "
                    'Return strictly JSON: {"reply": "<answer>"}.\n\n'
                    f"Project: {pdet['id']} | Mode: {pdet['mode']} | Paused: {pdet['paused']} | Tracker: {pdet['tracker']}\n"
                    f"Effective budgets: {pdet['budgets']} (overridden={pdet['limits_overridden']})\n"
                    f"Today usage: {pdet['usage']}\n"
                    f"Repos: {sorted(pdet['repos'].keys())}\n"
                    f"Last poll: {pdet.get('last_poll')}\n"
                    f"Task counts: {ptasks['status_counts']}\n"
                    f"Top tasks:\n" + ("\n".join(t_lines) or "(none)") + "\n\n"
                    + "Dialog history:\n"
                    + "\n".join(hist_lines)
                )
                reply = self._run_dialog_chat(project_id=project_id, run_id=f"project-chat:{project_id}", prompt=prompt)
                ai_msg = self.store.add_dialog_message(
                    message_id=str(uuid4()),
                    project_id=project_id,
                    task_key="",
                    run_id="",
                    role="assistant",
                    author="ai",
                    mode="chat",
                    content=reply,
                    synced_to_tracker=False,
                )

            self.journal.emit(
                str(uuid4()),
                "project_dialog",
                "confirmed",
                {"mode": mode, "actor": auth.actor, "ticket_key": intake_result.get("ticket_key", "")},
                project_id=project_id,
            )
            return {
                "ok": True,
                "message": op_msg,
                "reply": ai_msg,
                "intake": intake_result,
                "messages": self.store.list_dialog_messages(project_id, "", limit=100),
            }

        return self._run_idempotent(f"proj_msg:{project_id}:{mode}", idempotency_key, _do)

    def list_panel_messages(self, auth: AuthContext, *, limit: int = 100) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_dialog_messages(PANEL_DIALOG_PROJECT_ID, "", limit=limit)

    def post_panel_message(
        self,
        auth: AuthContext,
        *,
        text: str,
        mode: str = "note",
        create_ticket: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if mode not in ("chat", "note", "intake"):
            raise ValueError("mode must be one of: chat, note, intake")
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("message text cannot be empty")
        if contains_secrets(raw):
            raise ValueError("message rejected due to raw secrets or credentials")

        def _do() -> dict[str, Any]:
            clean_text = redact_text(raw)[:4000]
            intake_result: dict[str, Any] = {}
            if mode == "intake":
                intake_result = self.submit_intake(
                    auth,
                    source="panel-dialog",
                    text=clean_text,
                    project_id="",
                    create_ticket=create_ticket,
                    auto_intent=True,
                )

            op_msg = self.store.add_dialog_message(
                message_id=str(uuid4()),
                project_id=PANEL_DIALOG_PROJECT_ID,
                task_key="",
                run_id="",
                role="operator",
                author=auth.actor,
                mode=mode,
                content=clean_text,
                synced_to_tracker=bool(intake_result.get("ticket_key")),
            )

            ai_msg: dict[str, Any] | None = None
            if mode == "chat":
                status_snap = self.get_status(auth)
                budgets = status_snap.get("budgets") or {}
                svcs = status_snap.get("services") or []
                svc_lines = [
                    f"- {s.get('name')}: {s.get('status')}"
                    + (f" ({redact_text(str(s.get('detail') or ''))[:120]})" if s.get("detail") else "")
                    for s in svcs[:15]
                ]
                projects = self.list_projects(auth)
                proj_lines = []
                for p in projects[:20]:
                    u = p.get("usage") or {}
                    b = p.get("budgets") or {}
                    lp = p.get("last_poll") or {}
                    poll_info = f"pending={lp.get('pending', 0)}" if lp else "no poll"
                    proj_lines.append(
                        f"- {p['id']} ({p.get('mode')}, {'paused' if p.get('paused') else 'active'}): "
                        f"${float(u.get('daily_cost_usd') or 0.0):.2f}/${float(b.get('daily_cost_usd') or 0.0):.0f}, "
                        f"slots={u.get('active_runs', 0)}/{p.get('max_concurrency', 1)}, {poll_info}"
                    )
                feed = self.list_tasks(auth, sort="attention", limit=15)
                task_lines = [
                    f"- {t['project_id']}/{t['task_key']} [{t.get('effective_status')}] "
                    f"${float(t.get('total_cost_usd') or 0.0):.2f}: {redact_text(str(t.get('task_title') or ''))[:120]}"
                    for t in (feed.get("tasks") or [])[:12]
                ]
                approvals = self.list_approvals(auth, status="pending")
                ap_lines = [
                    f"- {a.get('project_id')}/{a.get('task_key') or '-'} ({a.get('kind')}): "
                    f"{redact_text(str(a.get('human_summary') or ''))[:140]}"
                    for a in approvals[:10]
                ]
                events = self.list_events(auth, limit=10)
                ev_lines = [
                    f"- {(e.get('occurred_at') or '')[11:19]} {e.get('project_id') or '-'} "
                    f"{e.get('stage')}:{e.get('state')}"
                    for e in events[:10]
                ]
                hist = self.store.list_dialog_messages(PANEL_DIALOG_PROJECT_ID, "", limit=12)
                hist_lines = [f"[{m['role']}]: {m['content']}" for m in hist[-10:]]
                prompt = (
                    "You are a concise, read-only Autofixer assistant answering an operator with global panel context "
                    "across all projects, services, queues, and system status. "
                    "Respond in Russian using plain language. Do not invent facts outside the provided context. "
                    'Return strictly JSON: {"reply": "<answer>"}.\n\n'
                    f"Global state: {'PAUSED' if budgets.get('global_paused') else 'ACTIVE'} | "
                    f"Slots: {budgets.get('active_global', 0)}/{budgets.get('max_global_concurrency', 0)} | "
                    f"Today spend: ${float(budgets.get('daily_cost_usd') or 0.0):.2f}/${float(budgets.get('daily_cost_limit_usd') or 0.0):.0f} | "
                    f"Tokens: {budgets.get('daily_tokens', 0)}/{budgets.get('daily_token_limit', 0)}\n"
                    f"Task counts: {feed.get('status_counts')}\n\n"
                    "Services:\n" + ("\n".join(svc_lines) or "(none)") + "\n\n"
                    "Projects:\n" + ("\n".join(proj_lines) or "(none)") + "\n\n"
                    "Top tasks (attention/problem/active):\n" + ("\n".join(task_lines) or "(none)") + "\n\n"
                    "Pending approvals:\n" + ("\n".join(ap_lines) or "(none)") + "\n\n"
                    "Recent events:\n" + ("\n".join(ev_lines) or "(none)") + "\n\n"
                    "Panel dialog history:\n" + "\n".join(hist_lines)
                )
                reply = self._run_dialog_chat(
                    project_id=PANEL_DIALOG_PROJECT_ID, run_id="panel-chat", prompt=prompt
                )
                ai_msg = self.store.add_dialog_message(
                    message_id=str(uuid4()),
                    project_id=PANEL_DIALOG_PROJECT_ID,
                    task_key="",
                    run_id="",
                    role="assistant",
                    author="ai",
                    mode="chat",
                    content=reply,
                    synced_to_tracker=False,
                )

            self.journal.emit(
                str(uuid4()),
                "panel_dialog",
                "confirmed",
                {"mode": mode, "actor": auth.actor, "ticket_key": intake_result.get("ticket_key", "")},
                project_id=PANEL_DIALOG_PROJECT_ID,
            )
            return {
                "ok": True,
                "message": op_msg,
                "reply": ai_msg,
                "intake": intake_result,
                "messages": self.store.list_dialog_messages(PANEL_DIALOG_PROJECT_ID, "", limit=100),
            }

        return self._run_idempotent(f"panel_msg:{mode}", idempotency_key, _do)

    def list_runs(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        runs = self.store.list_runs(project_id=project_id, status=status, limit=min(max(1, limit), 200))
        for item in runs:
            item.pop("diff_text", None)
            item["human_summary"] = format_run_summary(item)
        return runs

    def get_run(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        run["events"] = self.store.list_events(run_id=run_id, limit=100)
        return run

    def get_run_diff(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        return {"run_id": run_id, "branch": run["branch"], "repos": run["repos"], "diff": run.get("diff_text", "")}

    def get_run_ui_artifact(self, auth: AuthContext, run_id: str, filename: str) -> tuple[bytes, str]:
        self._require_scope(auth, "read")
        rid = str(run_id or "").strip()
        fname = str(filename or "").strip()
        if not rid or "/" in rid or "\\" in rid or ".." in rid:
            raise ValueError("invalid run_id")
        if not fname or "/" in fname or "\\" in fname or ".." in fname:
            raise ValueError("invalid filename")
        ext = Path(fname).suffix.lower()
        ctype_map = {
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
        }
        ctype = ctype_map.get(ext)
        if ctype is None:
            raise ValueError("unsupported artifact extension")
        ui_root = (self.store.db_path.parent / "ui-artifacts").resolve()
        run_dir = (ui_root / rid).resolve()
        if not run_dir.is_relative_to(ui_root) or not run_dir.is_dir():
            raise NotFoundError(f"ui artifact not found: {rid}/{fname}")
        target = run_dir / fname
        if target.is_symlink():
            raise ValueError("symlink artifacts are forbidden")
        resolved = target.resolve()
        if not resolved.is_relative_to(run_dir) or not resolved.is_file():
            raise NotFoundError(f"ui artifact not found: {rid}/{fname}")
        if resolved.stat().st_size > 5 * 1024 * 1024:
            raise ValueError("artifact exceeds size limit")
        return resolved.read_bytes(), ctype

    def list_approvals(self, auth: AuthContext, *, status: str | None = "pending") -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        items = self.store.list_approvals(status=status)
        for ap in items:
            raw_payload = ap.get("payload")
            payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
            ap["task_key"] = str(payload.get("task_key") or "")
            ap["task_title"] = redact_text(str(payload.get("task_title") or ""))
            ap["human_summary"] = format_approval_summary(ap)
        return items

    def list_ideas(self, auth: AuthContext, *, limit: int = 50) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_ideas(limit=min(max(1, limit), 200))

    def list_events(self, auth: AuthContext, *, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_events(project_id=project_id, limit=min(max(1, limit), 200))

    def trigger_poll(self, auth: AuthContext, *, idempotency_key: str | None = None) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            if self.poll_handler is None:
                return {"polled": False, "reason": "no poll handler configured"}
            return {"polled": True, "result": self.poll_handler()}

        return self._run_idempotent("poll", idempotency_key, _do)

    def get_sprint_status(self, auth: AuthContext, *, project_id: str = "") -> dict[str, Any]:
        self._require_scope(auth, "read")
        if self.sprint_handler is None:
            return {"ok": True, "items": []}
        return self.sprint_handler("status", project_id, True)

    def refill_sprint(
        self,
        auth: AuthContext,
        *,
        project_id: str = "",
        dry_run: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            if self.sprint_handler is None:
                return {"ok": False, "reason": "no sprint handler configured", "items": []}
            return self.sprint_handler("refill", project_id, dry_run)

        return self._run_idempotent("sprint_refill", idempotency_key, _do)

    # -- Intake operations (scope >= intake) --

    def _candidate_projects_list(self) -> list[dict[str, Any]]:
        return [
            {
                "id": p.id,
                "mode": p.mode,
                "board_id": p.tracker.board_id,
                "tracker_type": p.tracker.type,
                "repos": sorted(p.repos),
            }
            for p in self.profiles.values()
        ]

    def _invoke_intake_handler(
        self,
        source: str,
        actor: str,
        project_id: str,
        clean_text: str,
        *,
        labels: tuple[str, ...] = (),
        task_type: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        if self.intake_handler is None:
            return {}
        sig = inspect.signature(self.intake_handler)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if accepts_var_kw or "labels" in params:
            kwargs["labels"] = labels
        if accepts_var_kw or "task_type" in params:
            kwargs["task_type"] = task_type
        if accepts_var_kw or "idempotency_key" in params:
            kwargs["idempotency_key"] = idempotency_key
        extra = self.intake_handler(source, actor, project_id, clean_text, **kwargs)
        ticket_key = str(extra.get("ticket_key") or "").strip()
        target_pid = str(extra.get("project_id") or project_id).strip()
        prof = self.profiles.get(target_pid)
        if ticket_key and prof is not None:
            first_line = clean_text.splitlines()[0][:120] if clean_text else ticket_key
            self.store.upsert_board_queue_item(
                prof.tracker.board_id,
                {
                    "task_key": ticket_key,
                    "title": str(extra.get("title") or first_line),
                    "status": str(extra.get("board_status") or prof.tracker.todo),
                    "ticket_url": str(extra.get("ticket_url") or ""),
                    "task_type": str(extra.get("task_type") or task_type or "Bug"),
                },
            )
        return extra

    def _analyze_intake(
        self,
        clean_text: str,
        *,
        project_id: str = "",
        auto_intent: bool = True,
    ) -> dict[str, Any]:
        all_profiles = list(self.profiles.values())
        if project_id:
            if self.profiles and project_id not in self.profiles:
                raise ValueError(f"unknown project_id for ticket creation: {project_id!r}")
            return {
                "intent": "ticket",
                "project_id": project_id,
                "work_type": "bug",
                "complexity": "medium",
                "confidence": 1.0,
                "rationale": "Проект указан вручную",
                "ambiguous": False,
            }
        if self.router is not None and all_profiles:
            dec = TaskClassifier(self.router).classify_intake(
                clean_text,
                all_profiles,
                run_id=str(uuid4()),
                auto_intent=auto_intent,
            )
            return dec.to_dict()
        return {
            "intent": "ambiguous",
            "project_id": "",
            "work_type": "needs_info",
            "complexity": "medium",
            "confidence": 0.0,
            "rationale": "Анализатор не подключён — выберите проект или сохраните как идею",
            "ambiguous": True,
        }

    def submit_intake(
        self,
        auth: AuthContext,
        *,
        source: str,
        text: str,
        project_id: str = "",
        create_ticket: bool = False,
        auto_intent: bool = False,
        dry_run: bool = False,
        labels: tuple[str, ...] = (),
        task_type: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "intake")
        if contains_secrets(text):
            raise ValueError("intake text contains a secret")
        clean_text = redact_text(text.strip())
        if not clean_text:
            raise ValueError("intake text cannot be empty")
        pid = str(project_id or "").strip()
        if pid and self.profiles and pid not in self.profiles:
            raise ValueError(f"unknown project_id for ticket creation: {pid!r}")

        if dry_run:
            cls = self._analyze_intake(clean_text, project_id=pid, auto_intent=auto_intent)
            candidates = self._candidate_projects_list()
            first_line = next((ln.strip() for ln in clean_text.splitlines() if ln.strip()), "")
            draft_dict: dict[str, Any] = {
                "title": (first_line[:140] or "Новое обращение"),
                "description": clean_text,
                "work_type": cls["work_type"],
                "labels": list(labels),
                "project_id": cls["project_id"],
            }
            if cls["ambiguous"]:
                pred_action = "needs_clarification"
            elif auto_intent and cls["intent"] == "idea":
                pred_action = "saved_idea"
            else:
                pred_action = "ticket_created"
            return {
                "analyzed": True,
                "action": pred_action,
                "project_id": cls["project_id"],
                "ambiguous": bool(cls["ambiguous"]),
                "classification": cls,
                "candidates": candidates,
                "draft": draft_dict,
            }

        def _do() -> dict[str, Any]:
            if not create_ticket:
                idea = self.store.add_idea(
                    str(uuid4()),
                    source=source,
                    sender=auth.actor,
                    text=clean_text,
                    project_id=pid,
                    ticket_key="",
                )
                self.journal.emit(
                    str(uuid4()),
                    "intake_submit",
                    "confirmed",
                    {"idea_id": idea["idea_id"], "source": source, "ticket_key": "", "action": "saved_idea"},
                    project_id=idea["project_id"],
                )
                return {
                    "action": "saved_idea",
                    "routed_automatically": False,
                    "ambiguous": False,
                    "project_id": pid,
                    "idea": idea,
                }

            # Explicit project_id -> create directly on target project's board
            if pid:
                extra = self._invoke_intake_handler(
                    source,
                    auth.actor,
                    pid,
                    clean_text,
                    labels=labels,
                    task_type=task_type,
                    idempotency_key=idempotency_key or "",
                )
                ticket_key = str(extra.get("ticket_key", ""))
                idea = self.store.add_idea(
                    str(uuid4()),
                    source=source,
                    sender=auth.actor,
                    text=clean_text,
                    project_id=pid or str(extra.get("project_id", "")),
                    ticket_key=ticket_key,
                )
                self.journal.emit(
                    str(uuid4()),
                    "intake_submit",
                    "confirmed",
                    {"idea_id": idea["idea_id"], "source": source, "ticket_key": ticket_key},
                    project_id=idea["project_id"],
                )
                return {
                    "action": "ticket_created" if ticket_key else "saved_idea",
                    "routed_automatically": False,
                    "ambiguous": False,
                    "project_id": idea["project_id"],
                    "idea": idea,
                    **extra,
                }

            # Empty project_id + create_ticket=True -> analyzer-first routing
            cls = self._analyze_intake(clean_text, project_id="", auto_intent=auto_intent)
            candidates = self._candidate_projects_list()

            # Confident raw idea (when auto_intent=True)
            if auto_intent and not cls["ambiguous"] and cls["intent"] == "idea":
                idea = self.store.add_idea(
                    str(uuid4()),
                    source=source,
                    sender=auth.actor,
                    text=clean_text,
                    project_id=cls["project_id"],
                    ticket_key="",
                )
                self.journal.emit(
                    str(uuid4()),
                    "intake_submit",
                    "confirmed",
                    {"idea_id": idea["idea_id"], "source": source, "ticket_key": "", "action": "saved_idea"},
                    project_id=idea["project_id"],
                )
                return {
                    "action": "saved_idea",
                    "routed_automatically": True,
                    "ambiguous": False,
                    "project_id": cls["project_id"],
                    "classification": cls,
                    "candidates": candidates,
                    "idea": idea,
                }

            # Confident ticket for a configured project
            if not cls["ambiguous"] and cls["intent"] == "ticket" and cls["project_id"] in self.profiles:
                target_pid = cls["project_id"]
                extra = self._invoke_intake_handler(
                    source,
                    auth.actor,
                    target_pid,
                    clean_text,
                    labels=labels,
                    task_type=task_type,
                    idempotency_key=idempotency_key or "",
                )
                ticket_key = str(extra.get("ticket_key", ""))
                idea = self.store.add_idea(
                    str(uuid4()),
                    source=source,
                    sender=auth.actor,
                    text=clean_text,
                    project_id=target_pid,
                    ticket_key=ticket_key,
                )
                self.journal.emit(
                    str(uuid4()),
                    "intake_submit",
                    "confirmed",
                    {
                        "idea_id": idea["idea_id"],
                        "source": source,
                        "ticket_key": ticket_key,
                        "action": "ticket_created" if ticket_key else "saved_idea",
                        "routed_automatically": True,
                    },
                    project_id=target_pid,
                )
                return {
                    "action": "ticket_created" if ticket_key else "saved_idea",
                    "routed_automatically": True,
                    "ambiguous": False,
                    "project_id": target_pid,
                    "classification": cls,
                    "candidates": candidates,
                    "idea": idea,
                    **extra,
                }

            # Ambiguous -> save idea and create pending intake_routing approval
            idea_id = str(uuid4())
            idea = self.store.add_idea(
                idea_id,
                source=source,
                sender=auth.actor,
                text=clean_text,
                project_id=cls["project_id"],
                ticket_key="",
            )
            approval_id = str(uuid4())
            fallback_proj = cls["project_id"] or (candidates[0]["id"] if candidates else "")
            self.store.create_approval(
                approval_id,
                run_id=f"intake:{idea_id}",
                project_id=fallback_proj,
                kind="intake_routing",
                payload={
                    "idea_id": idea_id,
                    "source": source,
                    "text": clean_text,
                    "suggested_project_id": cls["project_id"],
                    "classification": cls,
                    "candidates": candidates,
                    "task_type": task_type,
                    "labels": list(labels),
                },
            )
            self.journal.emit(
                str(uuid4()),
                "intake_submit",
                "paused",
                {
                    "idea_id": idea_id,
                    "source": source,
                    "action": "needs_clarification",
                    "pending_approval_id": approval_id,
                },
                project_id=fallback_proj,
            )
            return {
                "action": "needs_clarification",
                "routed_automatically": False,
                "ambiguous": True,
                "pending_approval_id": approval_id,
                "project_id": cls["project_id"],
                "classification": cls,
                "candidates": candidates,
                "idea": idea,
            }

        return self._run_idempotent("submit_intake", idempotency_key, _do)

    # -- Control mutations (scope == control) --

    def pause(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            self.budgets.pause(project_id, reason=redact_text(reason))
            self.journal.emit(
                str(uuid4()),
                "control_pause",
                "paused",
                {"project_id": project_id or "global", "actor": auth.actor, "reason": redact_text(reason)},
                project_id=project_id or "",
            )
            return {"paused": True, "scope": project_id or "global"}

        return self._run_idempotent("pause", idempotency_key, _do)

    def resume(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            self.budgets.resume(project_id)
            self.journal.emit(
                str(uuid4()),
                "control_resume",
                "confirmed",
                {"project_id": project_id or "global", "actor": auth.actor},
                project_id=project_id or "",
            )
            return {"paused": False, "scope": project_id or "global"}

        return self._run_idempotent("resume", idempotency_key, _do)

    def decide_approval(
        self,
        auth: AuthContext,
        approval_id: str,
        *,
        decision: Literal["approved", "rejected"],
        project_id: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            existing = self.store.get_approval(approval_id)
            if existing is None:
                raise NotFoundError(f"approval not found: {approval_id}")

            # Validate target project up front for intake_routing approval before mutating approval state
            routing_target_project = ""
            if decision == "approved" and existing.get("kind") == "intake_routing":
                r_payload = existing.get("payload") or {}
                routing_target_project = (
                    str(project_id or "").strip()
                    or str(r_payload.get("suggested_project_id") or "").strip()
                )
                if not routing_target_project or (self.profiles and routing_target_project not in self.profiles):
                    raise ValueError(
                        f"valid project_id is required to approve intake_routing: {routing_target_project!r}"
                    )

            updated = self.store.decide_approval(approval_id, decision, auth.actor)
            assert updated is not None
            followup: dict[str, Any] = {}
            if (
                decision == "approved"
                and existing.get("kind") == "intake_routing"
                and self.intake_handler is not None
            ):
                r_payload = existing.get("payload") or {}
                followup = self._invoke_intake_handler(
                    str(r_payload.get("source") or "approval"),
                    auth.actor,
                    routing_target_project,
                    str(r_payload.get("text") or ""),
                    labels=tuple(str(x) for x in (r_payload.get("labels") or []) if str(x).strip()),
                    task_type=str(r_payload.get("task_type") or ""),
                    idempotency_key=f"intake-route-{approval_id}",
                )
                idea_id = str(r_payload.get("idea_id") or "").strip()
                if idea_id:
                    self.store.update_idea_ticket(
                        idea_id,
                        project_id=routing_target_project,
                        ticket_key=str(followup.get("ticket_key") or ""),
                    )
            elif (
                decision == "approved"
                and existing.get("kind") == "mcp_capability_needed"
                and self.intake_handler is not None
            ):
                payload = existing.get("payload") or {}
                caps = [str(c).strip() for c in payload.get("missing_mcp_capabilities", []) if str(c).strip()]
                parent_key = str(payload.get("task_key") or "")
                ctx_summary = redact_text(str(payload.get("summary") or ""))[:1500]
                lines = [
                    (
                        f"Extend read-only MCP capabilities required by {parent_key}."
                        if parent_key
                        else "Extend read-only MCP capabilities."
                    ),
                    "",
                    "Missing read-only MCP capabilities:",
                    *(f"- {cap}" for cap in caps),
                ]
                if ctx_summary:
                    lines.extend(["", "Context:", ctx_summary])
                sig = inspect.signature(self.intake_handler)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                kwargs: dict[str, Any] = {}
                if accepts_var_kw or "task_type" in params:
                    kwargs["task_type"] = "Task"
                if accepts_var_kw or "idempotency_key" in params:
                    kwargs["idempotency_key"] = f"mcp-followup-{approval_id}"
                followup = self.intake_handler(
                    "approval",
                    auth.actor,
                    updated["project_id"],
                    "\n".join(lines),
                    **kwargs,
                )

            resumed: dict[str, Any] = {}
            cleared_deps: list[str] = []
            dedup_kinds = ("covered_by_open_pr", "open_pr_overlap", "duplicate_ticket", "in_flight_overlap")
            resumable_kinds = ("feature_plan", "risk_path", "audit_confirm", "plan_review_rejected") + dedup_kinds
            kind_s = str(existing.get("kind") or "")
            if decision == "approved" and kind_s in resumable_kinds:
                payload = existing.get("payload") or {}
                tk = str(payload.get("task_key") or "").strip()
                pid_s = str(updated["project_id"])
                if tk and kind_s in dedup_kinds:
                    for dep in self.store.list_dependencies(status="waiting", project_id=pid_s):
                        if str(dep.get("blocked_key") or "") == tk and str(dep.get("reason") or "") in (
                            "covered_by_open_pr",
                            "duplicate_of",
                            "in_flight_overlap",
                        ):
                            self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                            cleared_deps.append(str(dep["blocker_key"]))
                if tk and self.approval_resume_handler is not None:
                    try:
                        resumed = self.approval_resume_handler(pid_s, tk, kind_s)
                    except Exception as exc:
                        resumed = {"error": redact_text(str(exc))}
                if tk and isinstance(resumed, dict) and resumed.get("moved_to"):
                    self.store.sync_task_board_state(pid_s, tk, board_status=str(resumed["moved_to"]))

            run = self.store.get_run(updated["run_id"])
            if run is not None:
                ticket_note = f" (follow-up {followup['ticket_key']})" if followup.get("ticket_key") else ""
                is_rejected = decision != "approved"
                self.store.upsert_run(
                    run_id=run["run_id"],
                    project_id=run["project_id"],
                    board_id=run["board_id"],
                    task_key=run["task_key"],
                    task_version=run["task_version"],
                    work_type=run["work_type"],
                    complexity=run["complexity"],
                    status="approved" if not is_rejected else "obsolete",
                    summary=(
                        f"Отклонено оператором ({auth.actor}){ticket_note}"
                        if is_rejected
                        else f"Approval approved by {auth.actor}{ticket_note}"
                    ),
                )
                if is_rejected and existing.get("kind") != "intake_routing" and hasattr(self.store, "set_internal_task_stage"):
                    run_bid = str(run.get("board_id") or "")
                    run_tk = str(run.get("task_key") or "")
                    if run_bid and run_tk:
                        self.store.set_internal_task_stage(
                            run_bid,
                            run_tk,
                            "done",
                            project_id=str(run.get("project_id") or ""),
                        )
            self.journal.emit(
                str(uuid4()),
                "approval_" + decision,
                "confirmed",
                {
                    "approval_id": approval_id,
                    "run_id": updated["run_id"],
                    "actor": auth.actor,
                    **({"followup_ticket": followup["ticket_key"]} if followup.get("ticket_key") else {}),
                    **({"resumed_ticket": resumed} if resumed else {}),
                },
                project_id=updated["project_id"],
                run_id=updated["run_id"],
            )
            result: dict[str, Any] = {"approval": updated}
            if existing.get("kind") == "intake_routing":
                if decision == "approved":
                    result["action"] = "ticket_created" if followup.get("ticket_key") else "saved_idea"
                    result["project_id"] = routing_target_project
                    if followup.get("ticket_key"):
                        result["ticket_key"] = followup["ticket_key"]
                    if followup.get("ticket_url"):
                        result["ticket_url"] = followup["ticket_url"]
                else:
                    result["action"] = "saved_idea"
                    result["kept_in_inbox"] = True
                    result["idea_id"] = str((existing.get("payload") or {}).get("idea_id") or "")
            if followup.get("ticket_key"):
                result["followup_ticket"] = followup["ticket_key"]
                if followup.get("ticket_url"):
                    result["followup_ticket_url"] = followup["ticket_url"]
            if resumed:
                result["resumed_ticket"] = resumed
            return result

        return self._run_idempotent(f"approval:{approval_id}:{decision}", idempotency_key, _do)

    def merge_run_prs(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        confirm: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Two-step operator-confirmed PR merge chain (confirm=False -> preflight only; confirm=True -> execute)."""
        self._require_scope(auth, "control")

        def _preflight() -> tuple[dict[str, Any], ProjectProfile, dict[str, str], list[str], dict[str, dict[str, Any]], list[str]]:
            run = self.store.get_run(run_id)
            if run is None:
                raise NotFoundError(f"run not found: {run_id}")
            pid = str(run.get("project_id") or "")
            prof = self.profiles.get(pid)
            if prof is None:
                raise NotFoundError(f"project not found: {pid}")
            raw_prs = run.get("pr_urls")
            pr_urls: dict[str, str] = {
                str(k): str(v) for k, v in (raw_prs.items() if isinstance(raw_prs, dict) else []) if str(v).strip()
            }
            if not pr_urls:
                raise ValueError(f"run {run_id} has no PR links to merge")
            if self.hosting_factory is None:
                raise ValueError("PR hosting provider is not configured on this control server")

            branch = str(run.get("branch") or "")
            order, repos_info, blockers = preflight_run_merge_chain(
                prof,
                pr_urls=pr_urls,
                branch=branch,
                hosting_factory=self.hosting_factory,
            )
            return run, prof, pr_urls, order, repos_info, blockers

        if not confirm:
            run, prof, pr_urls, order, repos_info, blockers = _preflight()
            return {
                "confirmed": False,
                "merged": False,
                "ready": len(blockers) == 0,
                "run_id": run["run_id"],
                "project_id": prof.id,
                "task_key": run["task_key"],
                "branch": run.get("branch") or "",
                "order": order,
                "repos": repos_info,
                "blockers": blockers,
            }

        def _do() -> dict[str, Any]:
            run, prof, pr_urls, _, _, _ = _preflight()
            assert self.hosting_factory is not None
            chain = execute_run_merge_chain(
                prof,
                pr_urls=pr_urls,
                branch=str(run.get("branch") or ""),
                hosting_factory=self.hosting_factory,
            )
            order = chain["order"]
            repos_info = chain["repos"]
            merge_results = chain["results"]
            if not chain["merged"]:
                if chain.get("failed_repo"):
                    self.journal.emit(
                        str(uuid4()),
                        "pr_merge",
                        "rejected",
                        {"repo": chain["failed_repo"], "actor": auth.actor, "error": chain.get("error", ""), "results": merge_results},
                        project_id=prof.id,
                        run_id=run["run_id"],
                        task_key=run["task_key"],
                        task_version=run["task_version"],
                    )
                return {
                    "confirmed": True,
                    "merged": False,
                    "ready": False,
                    "run_id": run["run_id"],
                    "project_id": prof.id,
                    "task_key": run["task_key"],
                    "branch": run.get("branch") or "",
                    "order": order,
                    "repos": repos_info,
                    "results": merge_results,
                    "blockers": chain["blockers"],
                }

            self.store.upsert_run(
                run_id=run["run_id"],
                project_id=prof.id,
                board_id=run["board_id"],
                task_key=run["task_key"],
                task_version=run["task_version"],
                work_type=run["work_type"],
                complexity=run["complexity"],
                status="merged",
                branch=run.get("branch") or "",
                repos=run.get("repos") or {},
                pr_urls=pr_urls,
                diff_text=run.get("diff_text") or "",
                summary=run.get("summary") or "",
                tokens_used=int(run.get("tokens_used", 0)),
                cost_usd=float(run.get("cost_usd", 0.0)),
                is_backlog=bool(run.get("is_backlog", False)),
            )
            post_merge: dict[str, Any] = {}
            if self.merge_post_hook is not None:
                try:
                    post_merge = self.merge_post_hook(prof.id, str(run["task_key"]), pr_urls, auth.actor)
                except Exception as exc:
                    post_merge = {"error": redact_text(str(exc))[:200]}

            self.journal.emit(
                str(uuid4()),
                "pr_merged",
                "confirmed",
                {
                    "actor": auth.actor,
                    "order": order,
                    "results": merge_results,
                    **({"post_merge": post_merge} if post_merge else {}),
                },
                project_id=prof.id,
                run_id=run["run_id"],
                task_key=run["task_key"],
                task_version=run["task_version"],
            )
            return {
                "confirmed": True,
                "merged": True,
                "ready": True,
                "run_id": run["run_id"],
                "project_id": prof.id,
                "task_key": run["task_key"],
                "branch": run.get("branch") or "",
                "order": order,
                "results": merge_results,
                "post_merge": post_merge,
                "blockers": [],
            }

        return self._run_idempotent(f"merge:{run_id}", idempotency_key, _do)

    def deploy_runtime(
        self,
        auth: AuthContext,
        *,
        dry_run: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Trigger operator-controlled runtime checkout update (dry_run or live)."""
        self._require_scope(auth, "control")
        handler = self.runtime_deploy_handler
        if handler is None:
            return {"ok": True, "deployed": False, "status": "disabled"}

        def _do() -> dict[str, Any]:
            return handler(bool(dry_run), auth.actor)

        cmd = f"runtime_deploy:{'dry_run' if dry_run else 'apply'}"
        return self._run_idempotent(cmd, idempotency_key, _do)

    def release_quarantine(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            rs = self.receipt_stores.get(project_id)
            if rs is None:
                raise NotFoundError(f"receipt store not found for project: {project_id}")
            released = rs.release_quarantine(task_key)
            self.journal.emit(
                str(uuid4()),
                "quarantine_release",
                "confirmed",
                {"project_id": project_id, "task_key": task_key, "released": released, "actor": auth.actor},
                project_id=project_id,
                task_key=task_key,
            )
            return {"project_id": project_id, "task_key": task_key, "released": released}

        return self._run_idempotent(f"quarantine:{project_id}:{task_key}", idempotency_key, _do)

    # -- Interactive dialog session registry & usage metering --

    def register_dialog_session(
        self,
        auth: AuthContext,
        *,
        project_id: str = "",
        task_key: str = "",
        agent_key: str = "shell",
        terminal_id: str = "",
        session_id: str | None = None,
        scope: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        af_root = str(Path(__file__).resolve().parents[2])
        is_panel = str(scope or "").strip().lower() == "panel" or project_id == PANEL_DIALOG_PROJECT_ID
        if is_panel:
            eff_project_id = PANEL_DIALOG_PROJECT_ID
            clean_task = ""
            ws_root = af_root
        else:
            prof = self.profiles.get(project_id)
            if prof is None:
                raise NotFoundError(f"project not found: {project_id}")
            eff_project_id = project_id
            clean_task = str(task_key or "").strip()[:120]
            ws_root = self._workspace_root(prof)
        clean_agent = str(agent_key or "shell").strip()[:60] or "shell"
        clean_term = str(terminal_id or "").strip()[:80]

        def _do() -> dict[str, Any]:
            sid = str(session_id or uuid4()).strip()
            existing = self.store.get_dialog_session(sid)
            if existing is not None:
                return {"session": existing, "marker": session_marker(sid), "autofixer_root": af_root}
            row = self.store.create_dialog_session(
                session_id=sid,
                project_id=eff_project_id,
                task_key=clean_task,
                agent_key=clean_agent,
                workspace_root=ws_root,
                terminal_id=clean_term,
            )
            self.journal.emit(
                str(uuid4()),
                "dialog_session_started",
                "confirmed",
                {
                    "session_id": sid,
                    "agent_key": clean_agent,
                    "terminal_id": clean_term,
                    "scope": "panel" if is_panel else ("task" if clean_task else "project"),
                    "actor": auth.actor,
                },
                project_id=eff_project_id,
                task_key=clean_task,
            )
            return {"session": row, "marker": session_marker(sid), "autofixer_root": af_root}

        return self._run_idempotent(
            f"dialog_session:{eff_project_id}:{clean_task}:{clean_agent}", idempotency_key, _do
        )

    def list_dialog_sessions(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        task_key: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_dialog_sessions(
            project_id=project_id or None,
            task_key=task_key,
            status=status or None,
            limit=limit,
        )

    def sync_dialog_session(
        self,
        auth: AuthContext,
        session_id: str,
        *,
        terminal_id: str | None = None,
        close: bool = False,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        sess = self.store.get_dialog_session(session_id)
        if sess is None:
            raise NotFoundError(f"dialog session not found: {session_id}")
        catalog = getattr(self.router, "catalog", None)
        delta = collect_session_usage_delta(sess, home=self.usage_home, catalog=catalog)
        if delta.tokens > 0 or delta.cost_usd > 0.0:
            self.budgets.record_usage(
                str(sess["project_id"]),
                f"dialog:{session_id}",
                delta.tokens,
                delta.cost_usd,
                model=delta.model or str(sess.get("last_model") or sess["agent_key"]),
                provider=str(sess["agent_key"]),
                tier="interactive",
                stage="interactive_dialog",
                input_tokens=delta.input_tokens,
                output_tokens=delta.output_tokens,
            )
        updated = self.store.update_dialog_session_sync(
            session_id,
            terminal_id=terminal_id,
            log_path=delta.log_path or None,
            cursor=delta.cursor,
            delta_tokens=delta.tokens,
            delta_input_tokens=delta.input_tokens,
            delta_output_tokens=delta.output_tokens,
            delta_cost_usd=delta.cost_usd,
            last_model=delta.model,
            close=close,
        )
        assert updated is not None
        return {
            "session": updated,
            "delta": {
                "tokens": delta.tokens,
                "input_tokens": delta.input_tokens,
                "output_tokens": delta.output_tokens,
                "cost_usd": delta.cost_usd,
                "model": delta.model,
            },
        }

    def close_dialog_session(self, auth: AuthContext, session_id: str) -> dict[str, Any]:
        return self.sync_dialog_session(auth, session_id, close=True)

    def sync_active_dialog_sessions(self, auth: AuthContext) -> dict[str, Any]:
        self._require_scope(auth, "control")
        active = self.store.list_dialog_sessions(status="active", limit=200)
        synced = 0
        total_delta_tokens = 0
        total_delta_cost = 0.0
        for sess in active:
            try:
                res = self.sync_dialog_session(auth, str(sess["session_id"]))
                synced += 1
                total_delta_tokens += int(res["delta"]["tokens"])
                total_delta_cost += float(res["delta"]["cost_usd"])
            except Exception:
                continue
        return {
            "synced": synced,
            "delta_tokens": total_delta_tokens,
            "delta_cost_usd": round(total_delta_cost, 6),
        }

    # -- Tracker-agnostic dialog bridge --

    def _get_tracker_for_project(self, project_id: str) -> tuple[ProjectProfile, Any]:
        prof = self.profiles.get(project_id)
        if prof is None:
            raise NotFoundError(f"project not found: {project_id}")
        adapter = self.tracker_lookup(project_id) if self.tracker_lookup is not None else None
        if adapter is None:
            raise ValueError(f"tracker adapter is not configured for project {project_id}")
        return prof, adapter

    @staticmethod
    def _serialize_tracker_task(task: Any, *, include_details: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key": str(task.key),
            "title": redact_text(str(task.title or "")),
            "status": str(task.status or ""),
            "task_type": str(task.task_type or ""),
            "labels": list(task.labels or ()),
            "version": int(task.version or 1),
            "assignee": redact_text(str(task.assignee or "")),
            "url": str(task.url or ""),
            "sprint_id": str(task.sprint_id or ""),
        }
        if include_details:
            out["description"] = redact_text(str(task.description or ""))
            out["comments"] = [redact_text(str(c)) for c in (task.comments or ())]
        return out

    def list_tracker_tasks(
        self,
        auth: AuthContext,
        project_id: str,
        *,
        query: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        self._require_scope(auth, "read")
        _, adapter = self._get_tracker_for_project(project_id)
        seen: dict[str, Any] = {}
        if hasattr(adapter, "list_active_sprint_tasks"):
            try:
                for t in adapter.list_active_sprint_tasks():
                    seen[str(t.key)] = t
            except Exception:
                pass
        for t in adapter.list_pending():
            seen.setdefault(str(t.key), t)
        q = (query or "").strip().lower()
        items = []
        for t in seen.values():
            if q and q not in f"{t.key} {t.title} {t.status}".lower():
                continue
            items.append(self._serialize_tracker_task(t, include_details=False))
        capped = min(max(1, limit), 200)
        return {"project_id": project_id, "tasks": items[:capped], "total": len(items)}

    def get_tracker_task(self, auth: AuthContext, project_id: str, task_key: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        _, adapter = self._get_tracker_for_project(project_id)
        task_obj = adapter.get_task(task_key)
        self.store.sync_task_board_state(
            project_id,
            task_key,
            board_status=task_obj.status,
            task_title=task_obj.title,
            ticket_url=task_obj.url,
        )
        return {"project_id": project_id, "task": self._serialize_tracker_task(task_obj, include_details=True)}

    def post_tracker_comment(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        text: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        raw = str(text or "").strip()
        if not raw:
            raise ValueError("comment text cannot be empty")
        if contains_secrets(raw):
            raise ValueError("tracker comment rejected due to raw secrets or credentials")
        clean = redact_text(raw)[:4000]
        _, adapter = self._get_tracker_for_project(project_id)

        def _do() -> dict[str, Any]:
            idem = idempotency_key or f"dlg-comment-{project_id}-{task_key}-{uuid4().hex[:8]}"
            adapter.post_comment(task_key, clean, idempotency_key=idem)
            runs = self.store.list_runs_for_task(project_id, task_key, limit=1)
            run_id = str(runs[0]["run_id"]) if runs else ""
            msg = self.store.add_dialog_message(
                message_id=f"msg-{uuid4().hex[:12]}",
                project_id=project_id,
                task_key=task_key,
                run_id=run_id,
                role="user",
                author=auth.actor,
                mode="note",
                content=clean,
                synced_to_tracker=True,
            )
            self.journal.emit(
                str(uuid4()),
                "tracker_comment",
                "confirmed",
                {"project_id": project_id, "task_key": task_key, "actor": auth.actor},
                project_id=project_id,
                run_id=run_id,
                task_key=task_key,
            )
            return {"commented": True, "project_id": project_id, "task_key": task_key, "message": msg}

        return self._run_idempotent(f"tracker_comment:{project_id}:{task_key}", idempotency_key, _do)

    def update_tracker_task(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        description: str | None = None,
        append_description: str | None = None,
        column: str | None = None,
        requeue: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        if description is None and append_description is None and not column and not requeue:
            raise ValueError("provide description, append_description, column, or requeue=true")
        for field_name, val in (("description", description), ("append_description", append_description)):
            if val is not None and contains_secrets(str(val)):
                raise ValueError(f"tracker {field_name} rejected due to raw secrets or credentials")
        prof, adapter = self._get_tracker_for_project(project_id)

        def _do() -> dict[str, Any]:
            current = adapter.get_task(task_key)
            next_desc: str | None = None
            if description is not None:
                next_desc = redact_text(str(description).strip())[:16000]
            elif append_description is not None:
                addition = redact_text(str(append_description).strip())[:8000]
                if not addition:
                    raise ValueError("append_description cannot be empty")
                base_desc = (current.description or "").rstrip()
                next_desc = f"{base_desc}\n\n---\n{addition}" if base_desc else addition

            target_col = str(column or "").strip() or (prof.tracker.todo if requeue else "")
            if target_col and current.status.strip().lower() == target_col.strip().lower():
                target_col = ""

            idem = idempotency_key or f"dlg-update-{project_id}-{task_key}-{uuid4().hex[:8]}"
            updated = current
            if next_desc is not None:
                if not hasattr(adapter, "update_task"):
                    raise ValueError(f"tracker for project {project_id} does not support description updates")
                updated = adapter.update_task(
                    current,
                    description=next_desc,
                    column=target_col or None,
                    idempotency_key=idem,
                )
            elif target_col:
                updated = adapter.transition(current, target_col, idempotency_key=idem)

            quarantine_released = False
            if requeue:
                rs = self.receipt_stores.get(project_id)
                if rs is not None:
                    try:
                        quarantine_released = rs.release_quarantine(task_key)
                    except ValueError:
                        quarantine_released = False

            self.store.sync_task_board_state(
                project_id,
                task_key,
                board_status=updated.status,
                task_title=updated.title,
                ticket_url=updated.url,
            )
            audit_parts = []
            if append_description is not None:
                audit_parts.append(redact_text(str(append_description).strip())[:1500])
            elif description is not None:
                audit_parts.append("Обновлено описание задачи в трекере.")
            if target_col:
                audit_parts.append(f"Колонка -> {updated.status}")
            elif requeue:
                audit_parts.append("Задача возвращена в очередь")
            audit_text = "\n".join(audit_parts) or "Обновление задачи в трекере"
            runs = self.store.list_runs_for_task(project_id, task_key, limit=1)
            run_id = str(runs[0]["run_id"]) if runs else ""
            msg = self.store.add_dialog_message(
                message_id=f"msg-{uuid4().hex[:12]}",
                project_id=project_id,
                task_key=task_key,
                run_id=run_id,
                role="user",
                author=auth.actor,
                mode="note_and_requeue" if requeue else "note",
                content=audit_text,
                synced_to_tracker=True,
            )
            self.journal.emit(
                str(uuid4()),
                "tracker_update",
                "confirmed",
                {
                    "project_id": project_id,
                    "task_key": task_key,
                    "board_status": updated.status,
                    "requeue": requeue,
                    "quarantine_released": quarantine_released,
                    "actor": auth.actor,
                },
                project_id=project_id,
                run_id=run_id,
                task_key=task_key,
            )
            return {
                "project_id": project_id,
                "task": self._serialize_tracker_task(updated, include_details=True),
                "requeued": bool(requeue),
                "quarantine_released": quarantine_released,
                "message": msg,
            }

        return self._run_idempotent(f"tracker_update:{project_id}:{task_key}", idempotency_key, _do)

    def create_tracker_task(
        self,
        auth: AuthContext,
        project_id: str,
        *,
        title: str,
        description: str = "",
        task_type: str = "Task",
        labels: list[str] | tuple[str, ...] = (),
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        raw_title = str(title or "").strip()
        raw_desc = str(description or "").strip()
        if not raw_title:
            raise ValueError("task title cannot be empty")
        if contains_secrets(raw_title) or contains_secrets(raw_desc):
            raise ValueError("tracker task rejected due to raw secrets or credentials")
        clean_title = redact_text(raw_title)[:200]
        clean_desc = redact_text(raw_desc)[:16000]
        clean_type = str(task_type or "Task").strip() or "Task"
        clean_labels = tuple(str(x).strip() for x in labels if str(x).strip())
        _, adapter = self._get_tracker_for_project(project_id)

        def _do() -> dict[str, Any]:
            created = adapter.create_task(
                title=clean_title,
                description=clean_desc,
                labels=clean_labels,
                task_type=clean_type,
            )
            self.journal.emit(
                str(uuid4()),
                "tracker_create",
                "confirmed",
                {"project_id": project_id, "task_key": created.key, "actor": auth.actor},
                project_id=project_id,
                task_key=created.key,
            )
            return {
                "project_id": project_id,
                "task": self._serialize_tracker_task(created, include_details=True),
            }

        return self._run_idempotent(f"tracker_create:{project_id}", idempotency_key, _do)

    # ------------------------------------------------------------------
    # Interactive live worker sessions
    # ------------------------------------------------------------------

    @staticmethod
    def _read_session_meta(session_dir: str) -> dict[str, Any]:
        if not session_dir:
            return {}
        meta_path = Path(session_dir) / "ctl" / "meta.json"
        if not meta_path.is_file():
            return {}
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _read_session_events_file(
        session_dir: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], int]:
        if not session_dir:
            return [], max(0, int(after_seq))
        events_path = Path(session_dir) / "ctl" / "events.jsonl"
        if not events_path.is_file():
            return [], max(0, int(after_seq))
        items: list[dict[str, Any]] = []
        last_seq = max(0, int(after_seq))
        cap = max(1, min(500, int(limit)))
        try:
            with events_path.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, raw in enumerate(fh, start=1):
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    seq = int(rec.get("seq") or idx)
                    if seq > last_seq:
                        last_seq = seq
                    if seq <= after_seq:
                        continue
                    safe_rec: dict[str, Any] = {"seq": seq}
                    for k, v in rec.items():
                        if k == "seq":
                            continue
                        safe_rec[k] = redact_text(v)[:4000] if isinstance(v, str) else v
                    items.append(safe_rec)
        except OSError:
            return [], last_seq
        if len(items) > cap:
            items = items[-cap:]
        return items, last_seq

    @staticmethod
    def _append_session_ctl_event(session_dir: str, kind: str, **fields: Any) -> dict[str, Any]:
        if not session_dir:
            return {}
        ctl_dir = Path(session_dir) / "ctl"
        ctl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        events_path = ctl_dir / "events.jsonl"
        seq = 0
        if events_path.is_file():
            try:
                with events_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        if raw.strip():
                            seq += 1
            except OSError:
                pass
        seq += 1
        rec: dict[str, Any] = {
            "seq": seq,
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "kind": kind,
        }
        for k, v in fields.items():
            if v is None:
                continue
            rec[k] = redact_text(v)[:4000] if isinstance(v, str) else v
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def _compact_live_session(self, sess: dict[str, Any] | None) -> dict[str, Any] | None:
        if sess is None:
            return None
        sdir = str(sess.get("session_dir") or "")
        conv_id = str(sess.get("conversation_id") or "").strip()
        if not conv_id and sdir:
            meta = self._read_session_meta(sdir)
            conv_id = str(meta.get("conversation_id") or "").strip()
        events_count = 0
        if sdir:
            ev_path = Path(sdir) / "ctl" / "events.jsonl"
            if ev_path.is_file():
                try:
                    with ev_path.open("r", encoding="utf-8", errors="replace") as fh:
                        events_count = sum(1 for ln in fh if ln.strip())
                except OSError:
                    events_count = 0
        return {
            "run_id": str(sess["run_id"]),
            "project_id": str(sess["project_id"]),
            "task_key": str(sess["task_key"]),
            "status": str(sess["status"]),
            "provider": str(sess.get("provider") or ""),
            "tier_name": str(sess.get("tier_name") or ""),
            "model": str(sess.get("model") or ""),
            "effort": str(sess.get("effort") or ""),
            "stage": str(sess.get("stage") or ""),
            "attempt": int(sess.get("attempt") or 1),
            "conversation_id": conv_id,
            "interactive_supported": bool(sess.get("interactive_supported")),
            "resume_mode": str(sess.get("resume_mode") or ""),
            "last_error": str(sess.get("last_error") or ""),
            "events_count": events_count,
            "created_at": str(sess.get("created_at") or ""),
            "updated_at": str(sess.get("updated_at") or ""),
        }

    def _active_live_session_for_task(self, project_id: str, task_key: str) -> dict[str, Any] | None:
        if not hasattr(self.store, "get_latest_live_session_for_task"):
            return None
        sess = self.store.get_latest_live_session_for_task(project_id, task_key)
        if sess is None or str(sess.get("status") or "") not in ACTIVE_LIVE_SESSION_STATUSES:
            return None
        return self._compact_live_session(sess)

    def _require_live_session(self, run_id: str) -> dict[str, Any]:
        sess = self.store.get_live_session(run_id)
        if sess is None:
            raise NotFoundError(f"live session not found for run: {run_id}")
        return sess

    def get_live_session(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        sess = self._require_live_session(run_id)
        events, last_seq = self._read_session_events_file(str(sess.get("session_dir") or ""), after_seq=0, limit=200)
        return {
            "session": self._compact_live_session(sess),
            "events": events,
            "last_seq": last_seq,
        }

    def list_live_session_events(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> dict[str, Any]:
        self._require_scope(auth, "read")
        sess = self._require_live_session(run_id)
        events, last_seq = self._read_session_events_file(
            str(sess.get("session_dir") or ""),
            after_seq=after_seq,
            limit=limit,
        )
        return {
            "session": self._compact_live_session(sess),
            "events": events,
            "last_seq": last_seq,
        }

    def pause_live_session(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            sess = self._require_live_session(run_id)
            st = str(sess.get("status") or "")
            if st == "paused":
                return {"paused": True, "session": self._compact_live_session(sess)}
            if not bool(sess.get("interactive_supported")):
                raise ConflictError(
                    f"live session pause is not supported for provider={sess.get('provider')!r}"
                )
            if st not in ("running", "chatting", "pausing"):
                raise ConflictError(
                    f"live session cannot be paused in status={st!r} (stage={sess.get('stage')!r})"
                )
            sdir = str(sess.get("session_dir") or "")
            if not sdir:
                raise ConflictError("live session directory missing")
            ctl_dir = Path(sdir) / "ctl"
            ctl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            pause_path = ctl_dir / "pause"
            tmp_path = ctl_dir / f".pause.{os.getpid()}.tmp"
            tmp_path.write_text(f"paused_by={auth.actor}\n", encoding="utf-8")
            tmp_path.replace(pause_path)
            updated = self.store.transition_live_session_status(
                run_id,
                expected_statuses=("running", "chatting", "pausing"),
                new_status="pausing",
            ) or self.store.get_live_session(run_id)
            self.journal.emit(
                str(uuid4()),
                "session_pause",
                "intent",
                {"actor": auth.actor, "run_id": run_id},
                project_id=str(sess["project_id"]),
                run_id=run_id,
                task_key=str(sess["task_key"]),
            )
            return {"paused": True, "session": self._compact_live_session(updated)}

        return self._run_idempotent(f"session_pause:{run_id}", idempotency_key, _do)

    def _resolve_session_tier(self, sess: dict[str, Any], prof: ProjectProfile | None):
        if self.router is None:
            raise ConflictError("LLM router is not configured on Control API server")
        tier_name = str(sess.get("tier_name") or "").strip()
        if tier_name and tier_name in self.router.catalog.tiers:
            tier = self.router.catalog.tiers[tier_name]
            if prof is not None:
                return self.router._apply_policy_auth(tier, prof.models)
            return tier
        if prof is not None:
            return self.router.select_worker_tier(prof.models, project_id=prof.id)
        first = next(iter(self.router.catalog.tiers.values()))
        return first

    def send_live_session_message(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        text: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        raw_text = str(text or "").strip()
        if not raw_text:
            raise ValueError("message text cannot be empty")
        if contains_secrets(raw_text):
            raise ValueError("message rejected due to raw secrets or credentials")

        def _do() -> dict[str, Any]:
            sess = self._require_live_session(run_id)
            if not bool(sess.get("interactive_supported")):
                raise ConflictError("interactive messaging is not supported for this session provider")
            sdir = str(sess.get("session_dir") or "")
            conv_id = str(sess.get("conversation_id") or "").strip()
            if not conv_id and sdir:
                conv_id = str(self._read_session_meta(sdir).get("conversation_id") or "").strip()
            if not conv_id:
                raise ConflictError("session has no conversation_id yet")
            if not sdir or not (Path(sdir) / "workspace").is_dir():
                raise ConflictError("session workspace is no longer available")
            if self.session_turn_runner is None and self.router is None:
                raise ConflictError("LLM router is not configured on Control API server")

            locked = self.store.transition_live_session_status(
                run_id,
                expected_statuses=("paused",),
                new_status="chatting",
                conversation_id=conv_id,
                last_error="",
            )
            if locked is None:
                cur = self.store.get_live_session(run_id)
                cur_st = str(cur.get("status") if cur else "unknown")
                raise ConflictError(f"session is busy or not paused (status={cur_st!r})")

            try:
                (Path(sdir) / "ctl" / "pause").unlink(missing_ok=True)
            except OSError:
                pass
            self._append_session_ctl_event(sdir, "operator_message", author=auth.actor, text=raw_text)
            self.journal.emit(
                str(uuid4()),
                "session_message",
                "intent",
                {"actor": auth.actor, "run_id": run_id},
                project_id=str(sess["project_id"]),
                run_id=run_id,
                task_key=str(sess["task_key"]),
            )

            def _run_turn() -> None:
                prof = self.profiles.get(str(sess["project_id"]))
                try:
                    if self.session_turn_runner is not None:
                        out = self.session_turn_runner(locked, raw_text)
                        reply_txt = str((out or {}).get("text") or "").strip()
                        new_cid = str((out or {}).get("conversation_id") or conv_id).strip()
                        if reply_txt:
                            self._append_session_ctl_event(sdir, "agent_message", text=reply_txt)
                    else:
                        if self.router is None:
                            raise RuntimeError("router is not configured for live session")
                        tier = self._resolve_session_tier(locked, prof)
                        bpol = prof.budgets if prof is not None else BudgetPolicy()
                        mcp_servers = prof.mcp_servers if prof is not None else ()
                        res, _cost = self.router.invoke(
                            project_id=str(sess["project_id"]),
                            run_id=run_id,
                            tier=tier,
                            budget_policy=bpol,
                            prompt=raw_text,
                            schema={},
                            allow_project_paused=True,
                            agentic=AgenticContext(
                                workspace_dir=Path(sdir) / "workspace",
                                mode="edit",
                                mcp_servers=mcp_servers,
                                timeout_s=900,
                                session_dir=Path(sdir),
                                resume_conversation_id=conv_id,
                                run_id=run_id,
                            ),
                            stage="session_chat",
                        )
                        new_cid = str(res.metadata.get("conversation_id") or conv_id).strip()
                    self.store.transition_live_session_status(
                        run_id,
                        expected_statuses=("chatting", "pausing"),
                        new_status="paused",
                        conversation_id=new_cid,
                        last_error="",
                    )
                    self.journal.emit(
                        str(uuid4()),
                        "session_message",
                        "confirmed",
                        {"actor": auth.actor, "run_id": run_id},
                        project_id=str(sess["project_id"]),
                        run_id=run_id,
                        task_key=str(sess["task_key"]),
                    )
                except SessionPausedError as exc:
                    self.store.transition_live_session_status(
                        run_id,
                        expected_statuses=("chatting", "pausing"),
                        new_status="paused",
                        conversation_id=exc.conversation_id or conv_id,
                        last_error="",
                    )
                    self.journal.emit(
                        str(uuid4()),
                        "session_pause",
                        "paused",
                        {"actor": auth.actor, "run_id": run_id},
                        project_id=str(sess["project_id"]),
                        run_id=run_id,
                        task_key=str(sess["task_key"]),
                    )
                except (RejectedReply, OSError, ValueError, Exception) as exc:
                    err_s = redact_text(str(exc))[:300]
                    self._append_session_ctl_event(sdir, "error", text=err_s)
                    self.store.transition_live_session_status(
                        run_id,
                        expected_statuses=("chatting", "pausing"),
                        new_status="paused",
                        conversation_id=conv_id,
                        last_error=err_s,
                    )
                    self.journal.emit(
                        str(uuid4()),
                        "session_message",
                        "rejected",
                        {"actor": auth.actor, "run_id": run_id, "error": err_s},
                        project_id=str(sess["project_id"]),
                        run_id=run_id,
                        task_key=str(sess["task_key"]),
                    )

            t = threading.Thread(target=_run_turn, name=f"session-chat-{run_id[:8]}", daemon=True)
            t.start()
            return {"accepted": True, "session": self._compact_live_session(locked)}

        return self._run_idempotent(f"session_message:{run_id}", idempotency_key, _do)

    def resume_live_session(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        mode: str = "continue",
        prompt: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")
        clean_mode = str(mode or "continue").strip().lower()
        if clean_mode not in ("continue", "verify_now"):
            raise ValueError("resume mode must be 'continue' or 'verify_now'")
        clean_prompt = str(prompt or "").strip()
        if clean_prompt and contains_secrets(clean_prompt):
            raise ValueError("resume prompt rejected due to raw secrets or credentials")

        def _do() -> dict[str, Any]:
            sess = self._require_live_session(run_id)
            updated = self.store.transition_live_session_status(
                run_id,
                expected_statuses=("paused",),
                new_status="resume_requested",
                resume_mode=clean_mode,
                resume_prompt=clean_prompt,
                last_error="",
            )
            if updated is None:
                raise ConflictError(f"session must be paused to resume (status={sess.get('status')!r})")
            sdir = str(sess.get("session_dir") or "")
            if sdir:
                try:
                    (Path(sdir) / "ctl" / "pause").unlink(missing_ok=True)
                except OSError:
                    pass
                self._append_session_ctl_event(
                    sdir,
                    "resumed",
                    author=auth.actor,
                    mode=clean_mode,
                    text=clean_prompt or ("Продолжить автовыполнение" if clean_mode == "continue" else "Проверить и опубликовать"),
                )
            self.journal.emit(
                str(uuid4()),
                "session_resume",
                "intent",
                {"actor": auth.actor, "run_id": run_id, "mode": clean_mode},
                project_id=str(sess["project_id"]),
                run_id=run_id,
                task_key=str(sess["task_key"]),
            )
            return {"resumed": True, "session": self._compact_live_session(updated)}

        return self._run_idempotent(f"session_resume:{run_id}:{clean_mode}", idempotency_key, _do)

    def close_live_session(
        self,
        auth: AuthContext,
        run_id: str,
        *,
        requeue: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            sess = self._require_live_session(run_id)
            run_row = self.store.get_run(run_id)
            updated = self.store.transition_live_session_status(
                run_id,
                expected_statuses=("paused", "failed", "resume_requested"),
                new_status="closed",
            )
            if updated is None and str(sess.get("status") or "") in ("running", "pausing", "chatting"):
                run_terminal = run_row is not None and str(run_row.get("status") or "").lower() in (
                    "failed",
                    "completed",
                    "merged",
                    "already_done",
                    "obsolete",
                    "done",
                    "budget_exhausted",
                    "error",
                    "timed_out",
                )
                lease_dead = False
                if self.is_lease_held_fn is not None:
                    bid = str(sess.get("board_id") or "").strip()
                    tk = str(sess.get("task_key") or "").strip()
                    if bid and tk:
                        try:
                            lease_dead = not self.is_lease_held_fn(bid, tk)
                        except Exception:
                            lease_dead = False
                if run_terminal or lease_dead:
                    updated = self.store.transition_live_session_status(
                        run_id,
                        expected_statuses=("running", "pausing", "chatting"),
                        new_status="closed",
                    )
            if updated is None:
                raise ConflictError(
                    f"session cannot be closed while active (status={sess.get('status')!r}); pause it first"
                )
            sdir = str(sess.get("session_dir") or "")
            if sdir:
                self._append_session_ctl_event(sdir, "closed", author=auth.actor)
                cleanup_session_runtime_dirs(sdir)
            if run_row is not None and str(run_row.get("status") or "") in ("running", "in_progress", "in_review", "fixing", "paused"):
                self.store.upsert_run(
                    run_id=run_id,
                    project_id=str(run_row["project_id"]),
                    board_id=str(run_row.get("board_id") or ""),
                    task_key=str(run_row["task_key"]),
                    task_version=int(run_row.get("task_version") or 0),
                    work_type=str(run_row.get("work_type") or "bug"),
                    complexity=str(run_row.get("complexity") or "low"),
                    status="failed",
                    summary="Сессия закрыта оператором",
                    is_backlog=bool(run_row.get("is_backlog")),
                )
            if requeue and hasattr(self.store, "clear_patch_checkpoint"):
                self.store.clear_patch_checkpoint(str(sess["project_id"]), str(sess["task_key"]))
            self.journal.emit(
                str(uuid4()),
                "session_close",
                "confirmed",
                {"actor": auth.actor, "run_id": run_id, "requeue": bool(requeue)},
                project_id=str(sess["project_id"]),
                run_id=run_id,
                task_key=str(sess["task_key"]),
            )
            return {"closed": True, "session": self._compact_live_session(updated)}

        return self._run_idempotent(f"session_close:{run_id}", idempotency_key, _do)

    def get_live_session_attach_command(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "control")
        sess = self._require_live_session(run_id)
        if not bool(sess.get("interactive_supported")):
            raise ConflictError("interactive terminal attach is only supported for agy sessions")
        if str(sess.get("status") or "") != "paused":
            raise ConflictError(f"session must be paused before attaching terminal (status={sess.get('status')!r})")
        sdir = str(sess.get("session_dir") or "")
        conv_id = str(sess.get("conversation_id") or "").strip()
        if not conv_id and sdir:
            conv_id = str(self._read_session_meta(sdir).get("conversation_id") or "").strip()
        if not conv_id or not sdir:
            raise ConflictError("session conversation_id or workspace directory unavailable")
        prof = self.profiles.get(str(sess["project_id"]))
        tier = self._resolve_session_tier(sess, prof)
        provider_obj = self.router.provider_factory(tier) if self.router is not None else None
        if isinstance(provider_obj, ContainerLLMProvider):
            executor = provider_obj.executor
        else:
            executor = AuthorExecutor(self.router.catalog.network if self.router is not None else None)
        auth_file = Path(tier.auth_path).expanduser() if getattr(tier, "auth_path", "") else None
        desc = executor.build_interactive_attach_command(
            session_dir=Path(sdir),
            conversation_id=conv_id,
            model=str(sess.get("model") or tier.model),
            effort=str(sess.get("effort") or tier.effort),
            mcp_servers=prof.mcp_servers if prof is not None else (),
            auth_file=auth_file,
        )
        return {
            "run_id": run_id,
            "project_id": str(sess["project_id"]),
            "task_key": str(sess["task_key"]),
            **desc,
        }
