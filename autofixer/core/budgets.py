"""Token/cost budgets, concurrency limits, and global/per-project kill-switch."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Iterator

from ..observability.store import StateStore
from .models import BacklogPolicy, BudgetPolicy, Task

DEFAULT_MIN_FREE_DISK_MB = 1024
DEFAULT_MIN_FREE_TMP_MB = 512


def _parse_min_mb_env(var_name: str, default: int) -> int:
    raw = os.environ.get(var_name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(0, val)


def check_disk_space(
    state_dir: Path,
    *,
    temp_dir: Path | None = None,
    min_state_mb: int | None = None,
    min_temp_mb: int | None = None,
) -> dict[str, Any]:
    """Verify free disk space on state_dir and temp_dir against minimum MB thresholds."""
    eff_state_min = (
        max(0, int(min_state_mb))
        if min_state_mb is not None
        else _parse_min_mb_env("AUTOFIXER_MIN_FREE_DISK_MB", DEFAULT_MIN_FREE_DISK_MB)
    )
    eff_tmp_min = (
        max(0, int(min_temp_mb))
        if min_temp_mb is not None
        else _parse_min_mb_env("AUTOFIXER_MIN_FREE_TMP_MB", min(DEFAULT_MIN_FREE_TMP_MB, eff_state_min))
    )

    def _existing_anchor(p: Path) -> Path:
        cur = Path(p).expanduser()
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        return cur

    targets: list[tuple[str, Path, int]] = [("state", _existing_anchor(state_dir), eff_state_min)]
    tmp_anchor = _existing_anchor(temp_dir if temp_dir is not None else Path(tempfile.gettempdir()))
    try:
        same_fs = os.stat(targets[0][1]).st_dev == os.stat(tmp_anchor).st_dev
    except OSError:
        same_fs = False
    if not same_fs:
        targets.append(("tmp", tmp_anchor, eff_tmp_min))

    checks: list[dict[str, Any]] = []
    all_ok = True
    parts: list[str] = []
    for name, anchor, min_mb in targets:
        try:
            usage = shutil.disk_usage(anchor)
            free_mb = int(usage.free // (1024 * 1024))
            total_mb = int(usage.total // (1024 * 1024))
            ok = free_mb >= min_mb
            checks.append(
                {
                    "name": name,
                    "path": str(anchor),
                    "free_mb": free_mb,
                    "total_mb": total_mb,
                    "min_mb": min_mb,
                    "ok": ok,
                }
            )
            free_gb = usage.free / (1024 ** 3)
            if ok:
                parts.append(f"{name} {free_gb:.1f} GB free")
            else:
                all_ok = False
                parts.append(f"{name} LOW ({free_mb} MB < {min_mb} MB)")
        except OSError as exc:
            all_ok = False
            checks.append(
                {
                    "name": name,
                    "path": str(anchor),
                    "free_mb": 0,
                    "total_mb": 0,
                    "min_mb": min_mb,
                    "ok": False,
                    "error": str(exc)[:120],
                }
            )
            parts.append(f"{name} check failed: {exc}")

    return {"ok": all_ok, "checks": checks, "detail": ", ".join(parts)}

PROJECT_LIMIT_BOUNDS: dict[str, tuple[type[int] | type[float], float, float]] = {
    "daily_cost_usd": (float, 0.01, 10_000.0),
    "daily_tokens": (int, 1_000, 1_000_000_000),
    "max_cost_usd_per_task": (float, 0.01, 5_000.0),
    "max_tokens_per_task": (int, 1_000, 500_000_000),
    "max_concurrency": (int, 1, 32),
}


class BudgetExceeded(RuntimeError):
    pass


class KillSwitchActive(RuntimeError):
    pass


class ConcurrencyLimitReached(RuntimeError):
    pass


def parse_task_created_ts(created_at: str) -> float | None:
    """Parse an ISO-8601 created_at string into a UTC POSIX timestamp, or None when absent/invalid."""
    raw = (created_at or "").strip()
    if not raw:
        return None
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def is_task_stale(task: Task, stale_after_days: int, *, now: datetime | None = None) -> bool:
    """Return True when task.created_at is older than stale_after_days."""
    ts = parse_task_created_ts(task.created_at)
    if ts is None:
        return False
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref.timestamp() - ts) > timedelta(days=stale_after_days).total_seconds()


def order_tasks_fresh_first(tasks: list[Task], stale_after_days: int, *, now: datetime | None = None) -> list[Task]:
    """Return fresh tasks ahead of aged backlog tasks, ordered newest-first by default inside each bucket."""
    def _sort_newest(bucket: list[tuple[int, Task]]) -> list[Task]:
        def _key(item: tuple[int, Task]) -> tuple[int, float, int]:
            idx, task = item
            ts = parse_task_created_ts(task.created_at)
            return (0, -ts, idx) if ts is not None else (1, 0.0, idx)
        return [task for _, task in sorted(bucket, key=_key)]

    fresh = [(i, t) for i, t in enumerate(tasks) if not is_task_stale(t, stale_after_days, now=now)]
    aged = [(i, t) for i, t in enumerate(tasks) if is_task_stale(t, stale_after_days, now=now)]
    return _sort_newest(fresh) + _sort_newest(aged)


def enforce_dependency_order(keys: list[str], blocker_pairs: list[tuple[str, str]]) -> list[str]:
    """Stably reorder keys so every (blocker, blocked) pair places blocker strictly before blocked."""
    key_set = set(keys)
    adj: dict[str, list[str]] = {k: [] for k in keys}
    indeg: dict[str, int] = {k: 0 for k in keys}
    seen_edges: set[tuple[str, str]] = set()
    for blocker, blocked in blocker_pairs:
        if blocker in key_set and blocked in key_set and blocker != blocked and (blocker, blocked) not in seen_edges:
            seen_edges.add((blocker, blocked))
            adj[blocker].append(blocked)
            indeg[blocked] += 1
    if not seen_edges:
        return list(keys)
    rank = {k: i for i, k in enumerate(keys)}
    ready = sorted([k for k in keys if indeg[k] == 0], key=lambda k: rank[k])
    out: list[str] = []
    while ready:
        cur = ready.pop(0)
        out.append(cur)
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda k: rank[k])
    if len(out) < len(keys):
        # Cycle fallback: append remaining keys in original order
        out.extend(k for k in keys if k not in set(out))
    return out


def order_tasks_with_queue_controls(
    tasks: list[Task],
    stale_after_days: int,
    controls: dict[str, dict[str, Any]],
    *,
    now: datetime | None = None,
    blocked_keys: set[str] | None = None,
    blocker_pairs: list[tuple[str, str]] | None = None,
) -> list[Task]:
    """Filter out held and blocked tasks (zero tokens) and sort by priority desc, then dependency & fresh-first."""
    blocked = blocked_keys or set()
    eligible = [
        t for t in tasks
        if not bool((controls.get(t.key) or {}).get("held")) and t.key not in blocked
    ]
    base = order_tasks_fresh_first(eligible, stale_after_days, now=now)
    ordered = sorted(
        base,
        key=lambda t: -int((controls.get(t.key) or {}).get("priority") or 0),
    )
    if blocker_pairs:
        by_key = {t.key: t for t in ordered}
        sorted_keys = enforce_dependency_order([t.key for t in ordered], blocker_pairs)
        ordered = [by_key[k] for k in sorted_keys if k in by_key]
    return ordered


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

    def get_project_limit_overrides(self, project_id: str) -> dict[str, int | float]:
        raw = self.store.get_flag(f"limits:project:{project_id}")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, int | float] = {}
        for k, v in data.items():
            if k in PROJECT_LIMIT_BOUNDS and isinstance(v, (int, float)) and not isinstance(v, bool):
                typ, lo, hi = PROJECT_LIMIT_BOUNDS[k]
                if math.isfinite(float(v)) and lo <= float(v) <= hi:
                    out[k] = int(v) if typ is int else round(float(v), 6)
        return out

    def set_project_limit_overrides(self, project_id: str, updates: dict[str, Any]) -> dict[str, int | float]:
        if not isinstance(updates, dict) or not updates:
            raise ValueError("limit updates must be a non-empty object")
        merged = self.get_project_limit_overrides(project_id)
        for key, raw_val in updates.items():
            if key not in PROJECT_LIMIT_BOUNDS:
                raise ValueError(f"unsupported or disallowed limit field: {key!r}")
            if raw_val is None:
                merged.pop(key, None)
                continue
            if isinstance(raw_val, bool):
                raise ValueError(f"invalid boolean value for {key!r}")
            typ, lo, hi = PROJECT_LIMIT_BOUNDS[key]
            try:
                num = int(raw_val) if typ is int else float(raw_val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid numeric value for {key!r}") from exc
            if not math.isfinite(float(num)) or not (lo <= float(num) <= hi):
                raise ValueError(f"{key!r} must be between {lo} and {hi}")
            merged[key] = int(num) if typ is int else round(float(num), 6)
        self.store.set_flag(f"limits:project:{project_id}", json.dumps(merged, sort_keys=True))
        return merged

    def reset_project_limit_overrides(self, project_id: str) -> None:
        self.store.set_flag(f"limits:project:{project_id}", "{}")

    def effective_policy(self, project_id: str, base: BudgetPolicy) -> BudgetPolicy:
        ov = self.get_project_limit_overrides(project_id)
        if not ov:
            return base
        return replace(
            base,
            daily_cost_usd=float(ov["daily_cost_usd"]) if "daily_cost_usd" in ov else base.daily_cost_usd,
            daily_tokens=int(ov["daily_tokens"]) if "daily_tokens" in ov else base.daily_tokens,
            max_cost_usd_per_task=float(ov["max_cost_usd_per_task"])
            if "max_cost_usd_per_task" in ov
            else base.max_cost_usd_per_task,
            max_tokens_per_task=int(ov["max_tokens_per_task"])
            if "max_tokens_per_task" in ov
            else base.max_tokens_per_task,
        )

    def effective_concurrency(self, project_id: str, base: int) -> int:
        ov = self.get_project_limit_overrides(project_id)
        return int(ov["max_concurrency"]) if "max_concurrency" in ov else base

    def has_daily_headroom(self, project_id: str, base_policy: BudgetPolicy) -> bool:
        eff = self.effective_policy(project_id, base_policy)
        day = self._today()
        proj_tokens, proj_cost = self.store.get_daily_usage(day, project_id=project_id)
        if proj_tokens >= eff.daily_tokens or proj_cost >= eff.daily_cost_usd:
            return False
        glob_tokens, glob_cost = self.store.get_daily_usage(day, project_id=None)
        if glob_tokens >= self.global_limits.daily_tokens or glob_cost >= self.global_limits.daily_cost_usd:
            return False
        return True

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

        eff = self.effective_policy(project_id, policy)
        day = self._today()
        proj_tokens, proj_cost = self.store.get_daily_usage(day, project_id=project_id)
        if proj_tokens + estimated_tokens > eff.daily_tokens:
            raise BudgetExceeded(f"project {project_id} daily token budget exhausted")
        if proj_cost + estimated_cost_usd > eff.daily_cost_usd:
            raise BudgetExceeded(f"project {project_id} daily USD budget exhausted")

        glob_tokens, glob_cost = self.store.get_daily_usage(day, project_id=None)
        if glob_tokens + estimated_tokens > self.global_limits.daily_tokens:
            raise BudgetExceeded("global daily token budget exhausted")
        if glob_cost + estimated_cost_usd > self.global_limits.daily_cost_usd:
            raise BudgetExceeded("global daily USD budget exhausted")

        if run_id is not None:
            run_tokens, run_cost = self.store.get_run_usage(run_id)
            if run_tokens + estimated_tokens > eff.max_tokens_per_task:
                raise BudgetExceeded(f"task {run_id} token budget exhausted")
            if run_cost + estimated_cost_usd > eff.max_cost_usd_per_task:
                raise BudgetExceeded(f"task {run_id} USD budget exhausted")

    def record_usage(
        self,
        project_id: str,
        run_id: str,
        tokens: int,
        cost_usd: float,
        *,
        model: str = "",
        provider: str = "",
        tier: str = "",
        stage: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        duration_ms: int = 0,
    ) -> None:
        if tokens < 0 or cost_usd < 0:
            raise ValueError("usage metrics must be non-negative")
        self.store.add_budget_usage(
            self._today(),
            project_id,
            run_id,
            tokens,
            cost_usd,
            model=model,
            provider=provider,
            tier=tier,
            stage=stage,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            duration_ms=duration_ms,
        )

    @contextmanager
    def acquire_slot(self, project_id: str, project_max_concurrency: int) -> Iterator[None]:
        eff_max = self.effective_concurrency(project_id, project_max_concurrency)
        with self._lock:
            if self.is_paused(project_id):
                raise KillSwitchActive(f"execution paused for project={project_id}")
            current_proj = self._active_by_project.get(project_id, 0)
            if self._active_global >= self.global_limits.max_concurrency:
                raise ConcurrencyLimitReached("global concurrency limit reached")
            if current_proj >= eff_max:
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
