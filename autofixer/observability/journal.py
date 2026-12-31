"""Append-only EventJournal backed by SQLite WAL with SSE pub/sub and fail-safe sinks."""
from datetime import datetime, timezone
import logging
import queue
import re
import threading
from typing import Any, Callable, Protocol
from uuid import UUID, uuid5

from ..core.security import redact_value
from .store import StateStore

STAGE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
VALID_STATES = frozenset({"intent", "confirmed", "failed", "uncertain", "rejected", "paused", "info", "deferred"})
VALID_COMPONENTS = frozenset({"worker", "tracker", "monitor", "triage", "llm", "runner", "control", "messenger"})

logger = logging.getLogger("autofixer.journal")


class EventSink(Protocol):
    def emit(self, event: dict[str, Any]) -> None: ...


class EventJournal:
    """Primary append-only journal committing to SQLite WAL and fanning out to SSE and sinks."""

    def __init__(
        self,
        store: StateStore,
        *,
        component: str = "worker",
        sinks: list[EventSink] | None = None,
    ):
        if component not in VALID_COMPONENTS:
            raise ValueError(f"unknown journal component: {component!r}")
        self.store = store
        self.component = component
        self.sinks: list[EventSink] = list(sinks or [])
        self._sub_lock = threading.Lock()
        self._subscribers: list[queue.Queue[dict[str, Any]]] = []

    def add_sink(self, sink: EventSink) -> None:
        self.sinks.append(sink)

    def subscribe(self) -> tuple[queue.Queue[dict[str, Any]], Callable[[], None]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._sub_lock:
            self._subscribers.append(q)

        def unsubscribe() -> None:
            with self._sub_lock:
                if q in self._subscribers:
                    self._subscribers.remove(q)

        return q, unsubscribe

    def emit(
        self,
        operation_id: str,
        stage: str,
        state: str,
        details: dict[str, Any] | None = None,
        *,
        project_id: str = "",
        run_id: str = "",
        task_key: str = "",
        task_version: int = 0,
        attempt: int = 0,
    ) -> str:
        if not STAGE_RE.fullmatch(stage):
            raise ValueError(f"invalid event stage: {stage!r}")
        if state not in VALID_STATES:
            raise ValueError(f"invalid event state: {state!r}")
        if type(task_version) is not int or task_version < 0:
            raise ValueError("task_version must be non-negative int")
        if type(attempt) is not int or attempt < 0:
            raise ValueError("attempt must be non-negative int")

        op_uuid = str(UUID(operation_id))
        event_id = str(uuid5(UUID(op_uuid), f"{self.component}/{stage}/{state}/{attempt}"))
        clean_details = redact_value(details or {})
        row = {
            "event_id": event_id,
            "schema_version": 1,
            "operation_id": op_uuid,
            "project_id": project_id,
            "run_id": run_id or op_uuid,
            "component": self.component,
            "stage": stage,
            "state": state,
            "task_key": task_key,
            "task_version": task_version,
            "attempt": attempt,
            "occurred_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "details": clean_details,
        }
        inserted = self.store.insert_event(row)
        if not inserted:
            return event_id

        with self._sub_lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(row)
            except queue.Full:
                pass

        for sink in self.sinks:
            try:
                sink.emit(row)
            except Exception as exc:
                logger.warning("External event sink failed (%s): %s", type(sink).__name__, type(exc).__name__)
        return event_id
