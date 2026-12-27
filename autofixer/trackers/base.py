"""Tracker-agnostic board adapter protocol and in-memory test board."""
from dataclasses import dataclass, replace
import threading
from typing import Any, Protocol

from ..core.models import Task, TrackerConfig


class TrackerError(RuntimeError):
    pass


class ConflictError(TrackerError):
    pass


@dataclass(frozen=True)
class TrackerCapabilities:
    optimistic_locking: bool = False
    idempotency_keys: bool = False
    supports_create: bool = True


class TrackerAdapter(Protocol):
    config: TrackerConfig
    capabilities: TrackerCapabilities

    def list_pending(self) -> list[Task]: ...
    def get_task(self, key: str) -> Task: ...
    def claim(self, task: Task, *, idempotency_key: str) -> Task: ...
    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None: ...
    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task: ...
    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
    ) -> Task: ...


class InMemoryTracker:
    """Thread-safe in-memory tracker supporting optimistic or lockless modes for tests."""

    def __init__(self, config: TrackerConfig, *, optimistic_locking: bool = False):
        self.config = config
        self.capabilities = TrackerCapabilities(
            optimistic_locking=optimistic_locking,
            idempotency_keys=optimistic_locking,
            supports_create=True,
        )
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}
        self._comments: dict[str, list[str]] = {}
        self._seen_idem: set[str] = set()
        self._seq = 0

    def seed(self, task: Task) -> None:
        with self._lock:
            self._tasks[task.key] = task

    def comments_for(self, key: str) -> list[str]:
        with self._lock:
            return list(self._comments.get(key, []))

    def list_pending(self) -> list[Task]:
        with self._lock:
            result = []
            for task in self._tasks.values():
                if task.status != self.config.todo:
                    continue
                if self.config.labels and not any(lbl in task.labels for lbl in self.config.labels):
                    continue
                result.append(task)
            return result

    def get_task(self, key: str) -> Task:
        with self._lock:
            if key not in self._tasks:
                raise TrackerError(f"task not found: {key}")
            return self._tasks[key]

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        return self.transition(task, self.config.progress, idempotency_key=idempotency_key)

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        with self._lock:
            if idempotency_key in self._seen_idem:
                return
            if key not in self._tasks:
                raise TrackerError(f"task not found: {key}")
            self._comments.setdefault(key, []).append(content)
            t = self._tasks[key]
            self._tasks[key] = replace(t, comments=(*t.comments, content))
            self._seen_idem.add(idempotency_key)

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        with self._lock:
            if idempotency_key in self._seen_idem:
                return self._tasks[task.key]
            current = self._tasks.get(task.key)
            if current is None:
                raise TrackerError(f"task not found: {task.key}")
            if self.capabilities.optimistic_locking and current.version != task.version:
                raise ConflictError(f"version mismatch for {task.key}")
            updated = replace(current, status=column, version=current.version + 1)
            self._tasks[task.key] = updated
            self._seen_idem.add(idempotency_key)
            return updated

    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
    ) -> Task:
        with self._lock:
            self._seq += 1
            prefix = (self.config.project or self.config.board_id).upper().replace("-", "_")
            key = f"{prefix}-{self._seq}"
            task = Task(
                board_id=self.config.board_id,
                key=key,
                version=1,
                title=title,
                description=description,
                status=self.config.todo,
                labels=labels or self.config.labels,
                task_type=task_type,
            )
            self._tasks[key] = task
            return task
