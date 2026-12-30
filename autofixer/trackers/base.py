"""Tracker-agnostic board adapter protocol and in-memory test board."""
from dataclasses import dataclass, replace
import threading
from typing import Any, Protocol

from ..core.models import PIPELINE_STAGE_LABELS, SprintInfo, Task, TrackerConfig


class TrackerError(RuntimeError):
    pass


class ConflictError(TrackerError):
    pass


@dataclass(frozen=True)
class TrackerCapabilities:
    optimistic_locking: bool = False
    idempotency_keys: bool = False
    supports_create: bool = True
    supports_sprints: bool = False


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

    def __init__(
        self,
        config: TrackerConfig,
        *,
        optimistic_locking: bool = False,
        supports_sprints: bool = False,
        use_active_sprint: bool = False,
    ):
        self.config = config
        self.use_active_sprint = use_active_sprint
        self.capabilities = TrackerCapabilities(
            optimistic_locking=optimistic_locking,
            idempotency_keys=optimistic_locking,
            supports_create=True,
            supports_sprints=supports_sprints,
        )
        self._lock = threading.Lock()
        self._tasks: dict[str, Task] = {}
        self._comments: dict[str, list[str]] = {}
        self._seen_idem: set[str] = set()
        self._active_sprint: SprintInfo | None = None
        self._sprints: dict[str, SprintInfo] = {}
        self._seq = 0

    def set_active_sprint(self, sprint: SprintInfo | None) -> None:
        with self._lock:
            self._active_sprint = sprint
            if sprint is not None and sprint.id:
                self._sprints[sprint.id] = sprint

    def set_sprints(self, sprints: list[SprintInfo]) -> None:
        with self._lock:
            self._sprints = {s.id: s for s in sprints if s.id}
            active = next((s for s in sprints if s.status.strip().lower() == "active"), None)
            self._active_sprint = active

    def list_sprints(
        self,
        *,
        statuses: tuple[str, ...] = ("active", "closed"),
        limit: int = 20,
    ) -> list[SprintInfo]:
        wanted = {s.strip().lower() for s in statuses}
        with self._lock:
            items = [
                sp for sp in self._sprints.values()
                if not wanted or sp.status.strip().lower() in wanted
            ]
            return items[:limit]

    def get_active_sprint(self) -> SprintInfo | None:
        with self._lock:
            if self._active_sprint is None:
                return None
            sp = self._active_sprint
            tasks = [t for t in self._tasks.values() if t.sprint_id == sp.id]
            todo_c = sum(1 for t in tasks if t.status == self.config.todo)
            done_c = sum(1 for t in tasks if t.status.upper() == "DONE")
            prog_c = len(tasks) - todo_c - done_c
            return SprintInfo(
                id=sp.id,
                name=sp.name,
                status=sp.status,
                start_day=sp.start_day,
                end_day=sp.end_day,
                todo_count=todo_c,
                in_progress_count=prog_c,
                done_count=done_c,
                total_count=len(tasks),
            )

    def list_active_sprint_tasks(self) -> list[Task]:
        with self._lock:
            if self._active_sprint is None:
                return []
            sid = self._active_sprint.id
            return [t for t in self._tasks.values() if t.sprint_id == sid]

    def move_to_active_sprint(self, task: Task, *, idempotency_key: str) -> Task:
        with self._lock:
            if idempotency_key in self._seen_idem:
                return self._tasks[task.key]
            if self._active_sprint is None:
                raise TrackerError("no active sprint")
            current = self._tasks.get(task.key)
            if current is None:
                raise TrackerError(f"task not found: {task.key}")
            updated = replace(current, sprint_id=self._active_sprint.id, version=current.version + 1)
            self._tasks[task.key] = updated
            self._seen_idem.add(idempotency_key)
            return updated

    def seed(self, task: Task) -> None:
        with self._lock:
            self._tasks[task.key] = task

    def comments_for(self, key: str) -> list[str]:
        with self._lock:
            return list(self._comments.get(key, []))

    def list_pending(self) -> list[Task]:
        with self._lock:
            queue_cols = {self.config.todo, "Не размечено", "В очереди"}
            result = []
            for task in self._tasks.values():
                if task.status not in queue_cols:
                    continue
                if self.config.assignee and task.assignee != self.config.assignee:
                    continue
                if self.config.labels and not any(lbl in task.labels for lbl in self.config.labels):
                    continue
                result.append(task)
            if self.use_active_sprint and self._active_sprint is not None:
                sid = self._active_sprint.id
                in_sprint = [t for t in result if t.sprint_id == sid]
                backlog = [t for t in result if t.sprint_id != sid]
                return in_sprint + backlog
            return result

    def list_project_labels(self) -> tuple[str, ...]:
        return ()

    def resolve_column_for_stage(self, stage: str, *, team: str = "") -> str:
        mapping = {
            "unlabeled": self.config.todo,
            "deferred": PIPELINE_STAGE_LABELS["deferred"],
            "ready": PIPELINE_STAGE_LABELS["ready"],
            "in_progress": self.config.progress,
            "in_review": PIPELINE_STAGE_LABELS["in_review"],
            "fixing": PIPELINE_STAGE_LABELS["fixing"],
            "ready_to_merge": self.config.review,
            "done": self.config.done,
            "needs_attention": self.config.rework,
        }
        return mapping.get(stage, PIPELINE_STAGE_LABELS.get(stage, stage))

    def set_stage(self, task: Task, stage: str, *, idempotency_key: str) -> Task:
        col = self.resolve_column_for_stage(stage, team=task.team)
        if not col or col == task.status:
            return task
        return self.transition(task, col, idempotency_key=idempotency_key)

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

    def update_task(
        self,
        task: Task,
        *,
        title: str | None = None,
        task_type: str | None = None,
        labels: tuple[str, ...] | list[str] | None = None,
        priority: str | None = None,
        description: str | None = None,
        column: str | None = None,
        idempotency_key: str,
    ) -> Task:
        with self._lock:
            if idempotency_key in self._seen_idem:
                return self._tasks[task.key]
            current = self._tasks.get(task.key)
            if current is None:
                raise TrackerError(f"task not found: {task.key}")
            if self.capabilities.optimistic_locking and current.version != task.version:
                raise ConflictError(f"version mismatch for {task.key}")
            updated = replace(
                current,
                title=title if title is not None else current.title,
                task_type=task_type if task_type is not None else current.task_type,
                labels=tuple(labels) if labels is not None else current.labels,
                description=description if description is not None else current.description,
                status=column if column else current.status,
                version=current.version + 1,
            )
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
        sprint_id: str = "",
    ) -> Task:
        with self._lock:
            self._seq += 1
            prefix = (self.config.project or self.config.board_id).upper().replace("-", "_")
            key = f"{prefix}-{self._seq}"
            eff_sprint = ""
            if sprint_id == "active" or (not sprint_id and self.use_active_sprint):
                eff_sprint = self._active_sprint.id if self._active_sprint is not None else ""
            elif sprint_id:
                eff_sprint = sprint_id
            task = Task(
                board_id=self.config.board_id,
                key=key,
                version=1,
                title=title,
                description=description,
                status=self.config.todo,
                labels=labels or self.config.labels,
                task_type=task_type,
                assignee=self.config.assignee,
                sprint_id=eff_sprint,
            )
            self._tasks[key] = task
            return task


class LocalTracker:
    """Board-less local tracker adapter backed directly by StateStore.internal_tasks."""

    def __init__(self, config: TrackerConfig, store: Any, *, project_id: str = ""):
        self.config = config
        self.store = store
        self.project_id = project_id
        self.capabilities = TrackerCapabilities(
            optimistic_locking=False,
            idempotency_keys=False,
            supports_create=True,
            supports_sprints=False,
        )

    @staticmethod
    def _row_to_task(row: dict[str, Any]) -> Task:
        stage = str(row.get("stage") or "unlabeled")
        status = "DONE" if stage == "done" else str(row.get("board_status") or "TODO")
        return Task(
            board_id=str(row.get("board_id") or ""),
            key=str(row.get("task_key") or ""),
            version=int(row.get("external_version") or 1),
            title=str(row.get("title") or ""),
            description=str(row.get("description") or ""),
            status=status,
            labels=tuple(row.get("labels") or ()),
            task_type=str(row.get("task_type") or "Bug"),
            assignee=str(row.get("assignee") or "me"),
            url=str(row.get("ticket_url") or ""),
            created_at=str(row.get("created_at") or ""),
            updated_at=str(row.get("updated_at") or ""),
            sprint_id=str(row.get("sprint_id") or ""),
            team=str(row.get("team") or ""),
        )

    def list_pending(self) -> list[Task]:
        rows = self.store.list_internal_tasks(
            board_id=self.config.board_id,
            stages=("unlabeled", "ready"),
        )
        return [self._row_to_task(r) for r in rows]

    def get_task(self, key: str) -> Task:
        row = self.store.get_internal_task(self.config.board_id, key)
        if row is None:
            raise TrackerError(f"local task not found: {key}")
        return self._row_to_task(row)

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        del idempotency_key
        updated = self.store.set_internal_task_stage(
            self.config.board_id,
            task.key,
            "in_progress",
            project_id=self.project_id,
        )
        return self._row_to_task(updated) if updated is not None else task

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        del key, content, idempotency_key

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        del idempotency_key
        low = (column or "").strip().lower()
        if low in ("done", "closed", "готово", self.config.done.strip().lower()):
            updated = self.store.set_internal_task_stage(
                self.config.board_id,
                task.key,
                "done",
                project_id=self.project_id,
                board_status="DONE",
            )
            return self._row_to_task(updated) if updated is not None else replace(task, status="DONE")
        return task

    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
    ) -> Task:
        row = self.store.create_local_task(
            self.project_id or self.config.project or self.config.board_id,
            title=title,
            description=description,
            task_type=task_type,
            labels=labels or self.config.labels,
            board_id=self.config.board_id,
        )
        return self._row_to_task(row)
