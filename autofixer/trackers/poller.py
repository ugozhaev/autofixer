"""Concurrent multi-board poller with isolated error backoff and internal lease ownership."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import logging
import time
from typing import Callable
from uuid import uuid4

from ..core.lease import LeaseBackend, LeaseError
from ..core.models import Task
from .base import ConflictError, TrackerAdapter, TrackerError

logger = logging.getLogger("autofixer.trackers.poller")


@dataclass
class BoardHealth:
    board_id: str
    consecutive_errors: int = 0
    backoff_until: float = 0.0
    last_error: str = ""
    last_polled: float = 0.0
    pending_count: int = 0


class MultiBoardPoller:
    """Polls heterogeneous boards in parallel without letting one board block others."""

    def __init__(
        self,
        adapters: list[TrackerAdapter],
        *,
        lease_factory: Callable[[], LeaseBackend] | None = None,
        max_workers: int = 4,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.adapters = {a.config.board_id: a for a in adapters}
        self.lease_factory = lease_factory
        self.max_workers = max(1, min(max_workers, len(adapters) or 1))
        self.clock = clock
        self.health: dict[str, BoardHealth] = {bid: BoardHealth(bid) for bid in self.adapters}

    def poll_once(self) -> dict[str, list[Task]]:
        now = self.clock()
        results: dict[str, list[Task]] = {}
        eligible_boards = [
            adapter
            for bid, adapter in self.adapters.items()
            if self.health[bid].backoff_until <= now
        ]
        if not eligible_boards:
            return results

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            futures = {pool.submit(adapter.list_pending): adapter.config.board_id for adapter in eligible_boards}
            for fut in as_completed(futures):
                bid = futures[fut]
                state = self.health[bid]
                state.last_polled = self.clock()
                try:
                    tasks = fut.result()
                    state.consecutive_errors = 0
                    state.backoff_until = 0.0
                    state.last_error = ""
                    state.pending_count = len(tasks)
                    results[bid] = tasks
                except (TrackerError, OSError, ValueError) as exc:
                    state.consecutive_errors += 1
                    delay = min(300.0, float(2 ** min(state.consecutive_errors, 8)))
                    state.backoff_until = self.clock() + delay
                    state.last_error = f"{type(exc).__name__}: {exc}"
                    logger.warning("Board %s poll failed (%s), backoff %.0fs", bid, type(exc).__name__, delay)
        return results

    def claim_with_lease(
        self,
        board_id: str,
        task: Task,
        *,
        mutate_external: bool = False,
        allow_closed_rework: bool = False,
    ) -> tuple[Task, LeaseBackend | None, str] | None:
        """Acquire exclusive internal lease and verify task is still open without moving external columns."""
        adapter = self.adapters[board_id]
        lease = self.lease_factory() if self.lease_factory else None
        token = str(uuid4())
        lease_key = f"{board_id}:{task.key}"
        try:
            if lease is not None:
                lease.acquire(lease_key, token)
            current = adapter.get_task(task.key)
            done_statuses = {adapter.config.done.strip().lower(), "done", "closed", "готово"}
            if not allow_closed_rework and current.status.strip().lower() in done_statuses:
                if lease is not None:
                    lease.close()
                return None
            if mutate_external or adapter.config.type == "local":
                claimed = adapter.claim(current, idempotency_key=token)
                return claimed, lease, token
            return current, lease, token
        except (LeaseError, ConflictError, TrackerError):
            if lease is not None:
                lease.close()
            return None
