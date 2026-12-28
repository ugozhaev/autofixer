"""Durable outbound tracker outbox helpers for outage-resilient bidirectional sync."""
from typing import Any
from uuid import uuid4

from ..core.models import Task
from ..core.security import redact_text
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from .base import TrackerAdapter, TrackerError


def safe_post_comment(
    store: StateStore,
    adapter: TrackerAdapter,
    *,
    project_id: str,
    board_id: str,
    task_key: str,
    body: str,
    idempotency_key: str = "",
) -> bool:
    """Post a tracker comment immediately; on transient tracker failure, enqueue it durably for later replay."""
    try:
        adapter.post_comment(task_key, body, idempotency_key=idempotency_key)
        return True
    except (TrackerError, OSError, RuntimeError) as exc:
        store.enqueue_tracker_op(
            project_id=project_id,
            board_id=board_id,
            task_key=task_key,
            op_kind="post_comment",
            payload={"body": body},
            idempotency_key=idempotency_key,
        )
        return False


def safe_transition(
    store: StateStore,
    adapter: TrackerAdapter,
    *,
    project_id: str,
    board_id: str,
    task: Task | None,
    task_key: str,
    target_column: str,
    idempotency_key: str = "",
) -> bool:
    """Transition a tracker card immediately; on transient tracker failure, enqueue it durably for later replay."""
    try:
        target_task = task if task is not None else adapter.get_task(task_key)
        if target_task.status.strip().lower() != target_column.strip().lower():
            adapter.transition(target_task, target_column, idempotency_key=idempotency_key)
        return True
    except (TrackerError, OSError, RuntimeError):
        store.enqueue_tracker_op(
            project_id=project_id,
            board_id=board_id,
            task_key=task_key,
            op_kind="transition",
            payload={"target_column": target_column},
            idempotency_key=idempotency_key,
        )
        return False


def flush_tracker_outbox(
    store: StateStore,
    trackers_by_board: dict[str, TrackerAdapter],
    *,
    healthy_boards: set[str] | None = None,
    journal: EventJournal | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Replay queued outbound tracker ops in chronological order once their board is healthy again."""
    pending = store.list_pending_tracker_ops(status="pending", limit=limit)
    delivered = 0
    failed = 0
    skipped_boards: set[str] = set()
    errors: list[str] = []

    for op in pending:
        bid = str(op["board_id"])
        if bid in skipped_boards:
            continue
        if healthy_boards is not None and bid not in healthy_boards:
            continue
        adapter = trackers_by_board.get(bid)
        if adapter is None:
            continue
        op_id = str(op["op_id"])
        op_kind = str(op["op_kind"])
        tk = str(op["task_key"])
        pid = str(op["project_id"])
        idem = str(op.get("idempotency_key") or op_id)
        payload = op.get("payload") or {}
        try:
            if op_kind == "post_comment":
                body = str(payload.get("body") or "")
                if body:
                    adapter.post_comment(tk, body, idempotency_key=idem)
            elif op_kind == "transition":
                target_col = str(payload.get("target_column") or "").strip()
                if target_col:
                    fresh = adapter.get_task(tk)
                    if fresh.status.strip().lower() != target_col.strip().lower():
                        adapter.transition(fresh, target_col, idempotency_key=idem)
            else:
                store.mark_tracker_op_retry(op_id, f"unsupported op_kind: {op_kind}", max_attempts=1)
                failed += 1
                continue
            store.mark_tracker_op_done(op_id)
            delivered += 1
            if journal is not None:
                journal.emit(
                    str(uuid4()),
                    "tracker_outbox",
                    "confirmed",
                    {"op_id": op_id, "op_kind": op_kind, "board_id": bid},
                    project_id=pid,
                    task_key=tk,
                )
        except (TrackerError, OSError, RuntimeError) as exc:
            err = redact_text(str(exc))[:240]
            store.mark_tracker_op_retry(op_id, err)
            failed += 1
            errors.append(f"{bid}/{tk}/{op_kind}: {err}")
            # Fail-fast for this board on transient/auth errors, but never head-of-line block on per-op validation errors.
            if "validation" not in err.lower():
                skipped_boards.add(bid)

    return {
        "checked": len(pending),
        "delivered": delivered,
        "failed": failed,
        "errors": errors,
    }
