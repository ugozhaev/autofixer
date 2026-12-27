"""Sprint capacity refill, stalled-card detection, and sprint status summaries."""
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from ..core.budgets import BudgetManager, order_tasks_fresh_first
from ..core.models import ProjectProfile, SprintInfo, Task
from ..core.security import redact_text
from ..observability.store import StateStore
from ..trackers.base import TrackerAdapter


def _parse_iso(raw: str) -> datetime | None:
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _sprint_dict(sp: SprintInfo | None) -> dict[str, Any] | None:
    if sp is None:
        return None
    return {
        "id": sp.id,
        "name": sp.name,
        "status": sp.status,
        "start_day": sp.start_day,
        "end_day": sp.end_day,
        "todo": sp.todo_count,
        "in_progress": sp.in_progress_count,
        "done": sp.done_count,
        "total": sp.total_count,
    }


def refill_active_sprint(
    profile: ProjectProfile,
    adapter: TrackerAdapter,
    budgets: BudgetManager,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Move prioritized eligible backlog tasks into the active sprint up to min_active_tasks."""
    if not adapter.capabilities.supports_sprints:
        return {"project_id": profile.id, "supported": False, "moved": [], "reason": "tracker_no_sprints"}
    if not profile.sprint.refill_enabled:
        return {"project_id": profile.id, "supported": True, "moved": [], "reason": "refill_disabled"}
    if budgets.is_paused(profile.id):
        return {"project_id": profile.id, "supported": True, "moved": [], "reason": "project_paused"}

    get_sprint = getattr(adapter, "get_active_sprint", None)
    move_fn = getattr(adapter, "move_to_active_sprint", None)
    if get_sprint is None or move_fn is None:
        return {"project_id": profile.id, "supported": False, "moved": [], "reason": "tracker_missing_methods"}

    active: SprintInfo | None = get_sprint()
    if active is None:
        return {"project_id": profile.id, "supported": True, "active_sprint": None, "moved": [], "reason": "no_active_sprint"}

    open_count = active.todo_count + active.in_progress_count
    if open_count >= profile.sprint.min_active_tasks or open_count >= profile.sprint.max_active_tasks:
        return {
            "project_id": profile.id,
            "supported": True,
            "active_sprint": _sprint_dict(active),
            "open_count": open_count,
            "moved": [],
            "reason": "capacity_satisfied",
        }

    need = min(
        profile.sprint.min_active_tasks - open_count,
        profile.sprint.max_active_tasks - open_count,
    )
    pending = adapter.list_pending()
    backlog_candidates = [
        t
        for t in pending
        if t.sprint_id != active.id and t.task_type not in profile.backlog.skip_task_types
    ]
    ordered = order_tasks_fresh_first(backlog_candidates, profile.backlog.stale_after_days)
    selected = ordered[: max(0, need)]

    moved: list[str] = []
    for task in selected:
        if not dry_run:
            move_fn(task, idempotency_key=f"autofixer-sprint-refill-{active.id}-{task.key}-{uuid4().hex[:8]}")
        moved.append(task.key)

    return {
        "project_id": profile.id,
        "supported": True,
        "dry_run": dry_run,
        "active_sprint": _sprint_dict(active),
        "open_count": open_count,
        "moved": moved,
        "reason": "refilled" if moved else "backlog_empty",
    }


def build_sprint_summary(
    profile: ProjectProfile,
    adapter: TrackerAdapter,
    store: StateStore,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build read-only active sprint status including column breakdown, stalled cards, and daily spend."""
    day = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    daily_tokens, daily_cost = store.get_daily_usage(day, project_id=profile.id)

    if not adapter.capabilities.supports_sprints:
        return {
            "project_id": profile.id,
            "board_id": profile.tracker.board_id,
            "supported": False,
            "active_sprint": None,
            "by_column": {},
            "stalled": [],
            "daily_tokens": daily_tokens,
            "daily_cost_usd": round(daily_cost, 6),
        }

    get_sprint = getattr(adapter, "get_active_sprint", None)
    list_sprint = getattr(adapter, "list_active_sprint_tasks", None)
    if get_sprint is None or list_sprint is None:
        return {
            "project_id": profile.id,
            "board_id": profile.tracker.board_id,
            "supported": False,
            "active_sprint": None,
            "by_column": {},
            "stalled": [],
            "daily_tokens": daily_tokens,
            "daily_cost_usd": round(daily_cost, 6),
        }

    active: SprintInfo | None = get_sprint()
    if active is None:
        return {
            "project_id": profile.id,
            "board_id": profile.tracker.board_id,
            "supported": True,
            "active_sprint": None,
            "by_column": {},
            "stalled": [],
            "daily_tokens": daily_tokens,
            "daily_cost_usd": round(daily_cost, 6),
        }

    tasks: list[Task] = list_sprint()
    by_col: dict[str, int] = {}
    stalled: list[dict[str, Any]] = []
    ref_time = now or datetime.now(timezone.utc)
    threshold = timedelta(hours=profile.sprint.stalled_hours)
    watch_cols = {c for c in (profile.tracker.approval, profile.tracker.review) if c}

    for task in tasks:
        by_col[task.status] = by_col.get(task.status, 0) + 1
        if task.status in watch_cols:
            ts = _parse_iso(task.updated_at or task.created_at)
            if ts is not None and (ref_time - ts) >= threshold:
                hours = int((ref_time - ts).total_seconds() // 3600)
                stalled.append(
                    {
                        "key": task.key,
                        "status": task.status,
                        "title": redact_text(task.title)[:80],
                        "stalled_hours": hours,
                    }
                )

    return {
        "project_id": profile.id,
        "board_id": profile.tracker.board_id,
        "supported": True,
        "active_sprint": _sprint_dict(active),
        "by_column": by_col,
        "stalled": stalled,
        "daily_tokens": daily_tokens,
        "daily_cost_usd": round(daily_cost, 6),
    }


def format_sprint_summary_text(items: list[dict[str, Any]]) -> str:
    """Render concise human-readable sprint summary for Telegram / CLI."""
    if not items:
        return "No sprint-enabled projects configured."
    lines: list[str] = []
    for item in items:
        pid = item["project_id"]
        if not item.get("supported"):
            lines.append(f"{pid}: sprints not supported by tracker")
            continue
        sp = item.get("active_sprint")
        if not sp:
            lines.append(f"{pid}: no active sprint (today: ${item.get('daily_cost_usd', 0.0):.4f})")
            continue
        line = (
            f"{pid} | {sp['name']} ({sp['start_day']}..{sp['end_day']}): "
            f"todo={sp['todo']}, in_progress={sp['in_progress']}, done={sp['done']} "
            f"| today: ${item.get('daily_cost_usd', 0.0):.4f}"
        )
        stalled = item.get("stalled") or []
        if stalled:
            keys = ", ".join(f"{s['key']}({s['status']},{s['stalled_hours']}h)" for s in stalled[:5])
            line += f"\n  stalled: {keys}"
        lines.append(line)
    return "\n".join(lines)
