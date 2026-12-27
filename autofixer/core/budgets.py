"""Token/cost budgets, concurrency limits, and global/per-project kill-switch."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import threading
from typing import Iterator

from ..observability.store import StateStore
from .models import BacklogPolicy, BudgetPolicy, Task


class BudgetExceeded(RuntimeError):
    pass


class KillSwitchActive(RuntimeError):
    pass


class ConcurrencyLimitReached(RuntimeError):
    pass


def is_task_stale(task: Task, stale_after_days: int, *, now: datetime | None = None) -> bool:
    """Return True when task.created_at is older than stale_after_days."""
    raw = task.created_at.strip()
    if not raw:
        return False
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ref = now or datetime.now(timezone.utc)
    return (ref - dt) > timedelta(days=stale_after_days)


def order_tasks_fresh_first(tasks: list[Task], stale_after_days: int, *, now: datetime | None = None) -> list[Task]:
    """Return fresh tasks ahead of aged backlog tasks while preserving relative order inside each bucket."""
    fresh = [t for t in tasks if not is_task_stale(t, stale_after_days, now=now)]
    aged = [t for t in tasks if is_task_stale(t, stale_after_days, now=now)]
    return fresh + aged


@dataclass(frozen=True)
class GlobalLimits:
    max_concurrency: int = 4
    daily_tokens: int = 5_000_000
    daily_cost_usd: float = 100.0


class BudgetManager:
    """Enforces kill-switches, concurrency caps, and task/daily token & USD budgets."""

    def __init__(self, store: StateStore, global_limits: GlobalLimits | None = None):
        self.store = store
        self.global_limits = global_limits or GlobalLimits()
        self._lock = threading.Lock()
        self._active_global = 0
        self._active_by_project: dict[str, int] = {}

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def is_paused(self, project_id: str | None = None) -> bool:
        if self.store.get_flag("pause:global") == "1":
            return True
        if project_id and self.store.get_flag(f"pause:project:{project_id}") == "1":
            return True
        return False

    def pause(self, project_id: str | None = None, *, reason: str = "") -> None:
        key = f"pause:project:{project_id}" if project_id else "pause:global"
        self.store.set_flag(key, "1")
        if reason:
            self.store.set_flag(key + ":reason", reason)

    def resume(self, project_id: str | None = None) -> None:
        key = f"pause:project:{project_id}" if project_id else "pause:global"
        self.store.set_flag(key, "0")

    def check_allowed(
        self,
        project_id: str,
        policy: BudgetPolicy,
        *,
        run_id: str | None = None,
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        allow_project_paused: bool = False,
    ) -> None:
        if self.is_paused(None if allow_project_paused else project_id):
            raise KillSwitchActive(f"execution paused for project={project_id}")

        day = self._today()
        proj_tokens, proj_cost = self.store.get_daily_usage(day, project_id=project_id)
        if proj_tokens + estimated_tokens > policy.daily_tokens:
            raise BudgetExceeded(f"project {project_id} daily token budget exhausted")
        if proj_cost + estimated_cost_usd > policy.daily_cost_usd:
            raise BudgetExceeded(f"project {project_id} daily USD budget exhausted")

        glob_tokens, glob_cost = self.store.get_daily_usage(day, project_id=None)
        if glob_tokens + estimated_tokens > self.global_limits.daily_tokens:
            raise BudgetExceeded("global daily token budget exhausted")
        if glob_cost + estimated_cost_usd > self.global_limits.daily_cost_usd:
            raise BudgetExceeded("global daily USD budget exhausted")

        if run_id is not None:
            run_tokens, run_cost = self.store.get_run_usage(run_id)
            if run_tokens + estimated_tokens > policy.max_tokens_per_task:
                raise BudgetExceeded(f"task {run_id} token budget exhausted")
            if run_cost + estimated_cost_usd > policy.max_cost_usd_per_task:
                raise BudgetExceeded(f"task {run_id} USD budget exhausted")

    def record_usage(self, project_id: str, run_id: str, tokens: int, cost_usd: float) -> None:
        if tokens < 0 or cost_usd < 0:
            raise ValueError("usage metrics must be non-negative")
        self.store.add_budget_usage(self._today(), project_id, run_id, tokens, cost_usd)

    def is_backlog_quota_available(self, project_id: str, policy: BacklogPolicy) -> bool:
        count, cost = self.store.get_daily_backlog_usage(self._today(), project_id)
        if count >= policy.daily_backlog_limit:
            return False
        if cost >= policy.daily_backlog_cost_usd:
            return False
        return True

    @contextmanager
    def acquire_slot(self, project_id: str, project_max_concurrency: int) -> Iterator[None]:
        with self._lock:
            if self.is_paused(project_id):
                raise KillSwitchActive(f"execution paused for project={project_id}")
            current_proj = self._active_by_project.get(project_id, 0)
            if self._active_global >= self.global_limits.max_concurrency:
                raise ConcurrencyLimitReached("global concurrency limit reached")
            if current_proj >= project_max_concurrency:
                raise ConcurrencyLimitReached(f"project {project_id} concurrency limit reached")
            self._active_global += 1
            self._active_by_project[project_id] = current_proj + 1
        try:
            yield
        finally:
            with self._lock:
                self._active_global = max(0, self._active_global - 1)
                remaining = self._active_by_project.get(project_id, 1) - 1
                if remaining <= 0:
                    self._active_by_project.pop(project_id, None)
                else:
                    self._active_by_project[project_id] = remaining

    def snapshot(self) -> dict[str, object]:
        day = self._today()
        glob_tokens, glob_cost = self.store.get_daily_usage(day, project_id=None)
        with self._lock:
            active_global = self._active_global
            active_projects = dict(self._active_by_project)
        return {
            "day": day,
            "global_paused": self.is_paused(),
            "active_global": active_global,
            "active_by_project": active_projects,
            "global_daily_tokens": glob_tokens,
            "global_daily_cost_usd": round(glob_cost, 6),
            "global_limits": {
                "max_concurrency": self.global_limits.max_concurrency,
                "daily_tokens": self.global_limits.daily_tokens,
                "daily_cost_usd": self.global_limits.daily_cost_usd,
            },
        }
