"""Zero-dependency SQLite WAL state store for events, runs, budgets, monitors, and control API."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from ..core.security import contains_secrets, redact_text, redact_value

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    operation_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    component TEXT NOT NULL,
    stage TEXT NOT NULL,
    state TEXT NOT NULL,
    task_key TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    details_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_events_project ON events(project_id, occurred_at);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    work_type TEXT NOT NULL,
    complexity TEXT NOT NULL,
    status TEXT NOT NULL,
    branch TEXT NOT NULL DEFAULT '',
    repos_json TEXT NOT NULL DEFAULT '{}',
    pr_urls_json TEXT NOT NULL DEFAULT '{}',
    diff_text TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    task_title TEXT NOT NULL DEFAULT '',
    ticket_url TEXT NOT NULL DEFAULT '',
    board_status TEXT NOT NULL DEFAULT '',
    board_synced_at TEXT NOT NULL DEFAULT '',
    sprint_id TEXT NOT NULL DEFAULT '',
    tokens_used INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    is_backlog INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    duration_seconds REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project_status ON runs(project_id, status);
CREATE INDEX IF NOT EXISTS idx_runs_project_task_updated ON runs(project_id, task_key, updated_at DESC);

CREATE TABLE IF NOT EXISTS budget_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_budget_day_project ON budget_usage(day, project_id);
CREATE INDEX IF NOT EXISTS idx_budget_run ON budget_usage(run_id);

CREATE TABLE IF NOT EXISTS monitor_fingerprints (
    fingerprint TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    monitor_name TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    occurrence_count INTEGER NOT NULL,
    ticket_key TEXT NOT NULL DEFAULT '',
    cooldown_until REAL NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_monitor_project_time ON monitor_fingerprints(project_id, first_seen);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idem_key TEXT PRIMARY KEY,
    command TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ideas (
    idea_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    sender TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    ticket_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_flags (
    flag_key TEXT PRIMARY KEY,
    flag_value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    dep_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    board_id TEXT NOT NULL,
    blocked_key TEXT NOT NULL,
    blocker_key TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting',
    created_at TEXT NOT NULL,
    unblocked_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_deps_status ON task_dependencies(status, project_id);

CREATE TABLE IF NOT EXISTS chat_messages (
    msg_uid TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    reply_to_message_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    task_key TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    is_resolution_hint INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_ts ON chat_messages(chat_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_messages_project_ts ON chat_messages(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_messages_task ON chat_messages(task_key);
CREATE INDEX IF NOT EXISTS idx_chat_messages_reply ON chat_messages(chat_id, reply_to_message_id);

CREATE TABLE IF NOT EXISTS pending_tracker_ops (
    op_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    op_kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    idempotency_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracker_ops_status ON pending_tracker_ops(status, board_id, created_at);

CREATE TABLE IF NOT EXISTS board_sprints (
    board_id TEXT NOT NULL,
    sprint_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    start_day TEXT NOT NULL DEFAULT '',
    end_day TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (board_id, sprint_id)
);

CREATE TABLE IF NOT EXISTS dialog_messages (
    message_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_key TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'note',
    content TEXT NOT NULL,
    synced_to_tracker INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dialog_scope ON dialog_messages(project_id, task_key, created_at);

CREATE TABLE IF NOT EXISTS dialog_sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_key TEXT NOT NULL DEFAULT '',
    agent_key TEXT NOT NULL,
    workspace_root TEXT NOT NULL DEFAULT '',
    terminal_id TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    total_tokens INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    last_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    started_at TEXT NOT NULL,
    last_synced_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_dialog_sessions_scope ON dialog_sessions(project_id, task_key, status);

CREATE TABLE IF NOT EXISTS task_queue_controls (
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    held INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (board_id, task_key)
);

CREATE TABLE IF NOT EXISTS board_queue_items (
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    ticket_url TEXT NOT NULL DEFAULT '',
    task_type TEXT NOT NULL DEFAULT '',
    sprint_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    board_position INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (board_id, task_key)
);
CREATE INDEX IF NOT EXISTS idx_board_queue_board ON board_queue_items(board_id, board_position);

CREATE TABLE IF NOT EXISTS internal_tasks (
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'unlabeled',
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    ticket_url TEXT NOT NULL DEFAULT '',
    task_type TEXT NOT NULL DEFAULT 'Bug',
    work_type TEXT NOT NULL DEFAULT 'bug',
    labels_json TEXT NOT NULL DEFAULT '[]',
    sprint_id TEXT NOT NULL DEFAULT '',
    team TEXT NOT NULL DEFAULT '',
    assignee TEXT NOT NULL DEFAULT '',
    board_status TEXT NOT NULL DEFAULT '',
    external_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (board_id, task_key)
);
CREATE INDEX IF NOT EXISTS idx_internal_tasks_stage ON internal_tasks(stage, board_id);
CREATE INDEX IF NOT EXISTS idx_internal_tasks_project ON internal_tasks(project_id, stage);

CREATE TABLE IF NOT EXISTS web_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked_at REAL
);
CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id, revoked_at);
CREATE INDEX IF NOT EXISTS idx_web_sessions_exp ON web_sessions(expires_at);

CREATE TABLE IF NOT EXISTS live_sessions (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    board_id TEXT NOT NULL DEFAULT '',
    task_key TEXT NOT NULL,
    task_version INTEGER NOT NULL DEFAULT 0,
    work_type TEXT NOT NULL DEFAULT 'bug',
    complexity TEXT NOT NULL DEFAULT 'low',
    provider TEXT NOT NULL DEFAULT '',
    tier_name TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'edit',
    attempt INTEGER NOT NULL DEFAULT 1,
    conversation_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    interactive_supported INTEGER NOT NULL DEFAULT 0,
    resume_mode TEXT NOT NULL DEFAULT '',
    resume_prompt TEXT NOT NULL DEFAULT '',
    session_dir TEXT NOT NULL DEFAULT '',
    base_commits_json TEXT NOT NULL DEFAULT '{}',
    is_backlog INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_context (
    project_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    task_dir TEXT NOT NULL DEFAULT '',
    base_commits_json TEXT NOT NULL DEFAULT '{}',
    worker_conversation_id TEXT NOT NULL DEFAULT '',
    worker_provider TEXT NOT NULL DEFAULT '',
    worker_model TEXT NOT NULL DEFAULT '',
    worker_turns INTEGER NOT NULL DEFAULT 0,
    reviewer_conversation_id TEXT NOT NULL DEFAULT '',
    reviewer_provider TEXT NOT NULL DEFAULT '',
    reviewer_model TEXT NOT NULL DEFAULT '',
    reviewer_turns INTEGER NOT NULL DEFAULT 0,
    handoff_summary TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, task_key)
);
CREATE INDEX IF NOT EXISTS idx_live_sessions_task ON live_sessions(project_id, task_key, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_sessions_status ON live_sessions(status, updated_at);
"""

TERMINAL_BOARD_STATUSES = frozenset(
    {"done", "closed", "resolved", "completed", "merged", "готово", "выполнено", "закрыто"}
)

_NON_EXEC_EVENT_STAGES = frozenset(
    {
        "board_poll",
        "pr_merged",
        "pr_conflict",
        "task_dialog",
        "project_dialog",
        "panel_dialog",
        "approval_approved",
        "approval_rejected",
        "task_unblock",
        "supervisor_unblock",
        "supervisor_stale",
        "supervisor_mcp",
        "supervisor_self_repair",
        "runtime_deploy",
        "control_pause",
        "control_resume",
        "task_queue_updated",
        "project_limits_update",
        "tracker_outbox",
        "tracker_comment",
        "tracker_update",
        "tracker_create",
        "dialog_session_started",
        "dialog_session_closed",
        "session_pause",
        "session_resume",
        "session_close",
        "session_message",
    }
)
ACTIVE_LIVE_SESSION_STATUSES = frozenset(
    {"running", "pausing", "paused", "chatting", "resume_requested"}
)
_DIALOG_BUDGET_STAGES = frozenset({"dialog_chat", "interactive_dialog"})
_COMPLETED_RUN_STATUSES = frozenset({"merged", "already_done", "obsolete", "closed_externally"})
_FAILED_RUN_STATUSES = frozenset({"failed", "error", "timed_out", "budget_exhausted"})
_IN_FLIGHT_RUN_STATUSES = frozenset(
    {"running", "queued", "held", "awaiting_approval", "published", "in_review", "pr_conflict", "approved", "paused"}
)
_HIST_GAP_CAP_SECONDS = 1800.0


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso_ts(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


_CHAT_MSG_REF_RE = re.compile(
    r"(?:https?://)?t\.me/c/\d+/(\d{2,12})\b|(?<!\w)#(\d{3,12})\b"
)


def extract_chat_message_refs(*texts: str) -> tuple[str, ...]:
    """Extract unique Telegram/chat message IDs referenced as `#12345` or `t.me/c/<chat>/<id>`."""
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in texts:
        if not raw:
            continue
        for match in _CHAT_MSG_REF_RE.finditer(str(raw)):
            mid = (match.group(1) or match.group(2) or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                ordered.append(mid)
    return tuple(ordered)


class StateStore:
    """Thread-safe SQLite WAL store backing journal, budgets, monitors, and Control API."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=30000;")
            self._conn.executescript(SCHEMA_SQL)
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "is_backlog" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN is_backlog INTEGER NOT NULL DEFAULT 0")
            if "task_title" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN task_title TEXT NOT NULL DEFAULT ''")
            if "ticket_url" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN ticket_url TEXT NOT NULL DEFAULT ''")
            if "board_status" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN board_status TEXT NOT NULL DEFAULT ''")
            if "board_synced_at" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN board_synced_at TEXT NOT NULL DEFAULT ''")
            if "sprint_id" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN sprint_id TEXT NOT NULL DEFAULT ''")
            if "started_at" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN started_at TEXT NOT NULL DEFAULT ''")
            if "finished_at" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN finished_at TEXT NOT NULL DEFAULT ''")
            if "duration_seconds" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN duration_seconds REAL NOT NULL DEFAULT 0.0")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_project_task_updated ON runs(project_id, task_key, updated_at DESC)"
            )
            bcols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(budget_usage)").fetchall()}
            for col_name, col_def in (
                ("model", "TEXT NOT NULL DEFAULT ''"),
                ("provider", "TEXT NOT NULL DEFAULT ''"),
                ("tier", "TEXT NOT NULL DEFAULT ''"),
                ("stage", "TEXT NOT NULL DEFAULT ''"),
                ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("duration_ms", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in bcols:
                    self._conn.execute(f"ALTER TABLE budget_usage ADD COLUMN {col_name} {col_def}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_budget_day_model ON budget_usage(day, model)")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- Flags (kill-switch, runtime state) --

    def get_flag(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT flag_value FROM runtime_flags WHERE flag_key = ?", (key,)).fetchone()
            return str(row["flag_value"]) if row else None

    def set_flag(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO runtime_flags(flag_key, flag_value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(flag_key) DO UPDATE SET flag_value = excluded.flag_value, updated_at = excluded.updated_at",
                (key, value, _now_iso()),
            )
            self._conn.commit()

    def delete_flag(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM runtime_flags WHERE flag_key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_flags_with_prefix(self, prefix: str) -> list[tuple[str, str]]:
        """Return (flag_key, flag_value) pairs whose key starts with prefix."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT flag_key, flag_value FROM runtime_flags WHERE flag_key LIKE ? ORDER BY flag_key ASC",
                (f"{prefix}%",),
            ).fetchall()
        return [(str(r["flag_key"]), str(r["flag_value"])) for r in rows]

    def count_post_merge_checks(self, *, project_id: str | None = None) -> dict[str, int]:
        """Return passed/failed/total counts of post_merge_check events."""
        clauses = ["stage = 'post_merge_check'"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT state, COUNT(*) AS cnt FROM events WHERE {where} GROUP BY state",
                params,
            ).fetchall()
        passed = 0
        failed = 0
        for row in rows:
            st = str(row["state"] or "")
            cnt = int(row["cnt"] or 0)
            if st == "confirmed":
                passed += cnt
            elif st in ("rejected", "failed"):
                failed += cnt
        return {"passed": passed, "failed": failed, "total": passed + failed}

    def get_model_override(self, project_id: str | None = None) -> dict[str, str]:
        key = f"model_override:project:{project_id}" if project_id else "model_override:global"
        raw = self.get_flag(key)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v).strip() for k, v in data.items() if str(k) in ("worker", "reviewer", "fast") and str(v).strip()}

    def set_model_override(
        self,
        project_id: str | None = None,
        *,
        worker: str | None = None,
        reviewer: str | None = None,
        fast: str | None = None,
        reset: bool = False,
    ) -> dict[str, str]:
        key = f"model_override:project:{project_id}" if project_id else "model_override:global"
        if reset:
            self.delete_flag(key)
            return {}
        current = self.get_model_override(project_id)
        for field_name, val in (("worker", worker), ("reviewer", reviewer), ("fast", fast)):
            if val is None:
                continue
            cleaned = str(val).strip()
            if not cleaned:
                current.pop(field_name, None)
            else:
                current[field_name] = cleaned
        if not current:
            self.delete_flag(key)
            return {}
        self.set_flag(key, json.dumps(current, ensure_ascii=False, sort_keys=True))
        return current

    def list_model_overrides(self) -> dict[str, Any]:
        out: dict[str, Any] = {"global": {}, "projects": {}}
        with self._lock:
            rows = self._conn.execute(
                "SELECT flag_key, flag_value FROM runtime_flags WHERE flag_key LIKE 'model_override:%'"
            ).fetchall()
        for row in rows:
            fkey = str(row["flag_key"])
            try:
                data = json.loads(str(row["flag_value"]))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            clean = {str(k): str(v).strip() for k, v in data.items() if str(k) in ("worker", "reviewer", "fast") and str(v).strip()}
            if fkey == "model_override:global":
                out["global"] = clean
            elif fkey.startswith("model_override:project:"):
                pid = fkey[len("model_override:project:"):]
                if pid and clean:
                    out["projects"][pid] = clean
        return out

    def save_patch_checkpoint(self, project_id: str, task_key: str, files_by_repo: dict[str, dict[str, str]]) -> None:
        key = f"checkpoint:{project_id}:{task_key}"
        payload = json.dumps(files_by_repo, ensure_ascii=False, sort_keys=True)
        if len(payload.encode("utf-8")) <= 2_000_000:
            self.set_flag(key, payload)

    def load_patch_checkpoint(self, project_id: str, task_key: str) -> dict[str, dict[str, str]]:
        raw = self.get_flag(f"checkpoint:{project_id}:{task_key}")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, dict[str, str]] = {}
        for repo, files in data.items():
            if isinstance(repo, str) and isinstance(files, dict):
                out[repo] = {str(p): str(c) for p, c in files.items() if isinstance(p, str) and isinstance(c, str)}
        return out

    def clear_patch_checkpoint(self, project_id: str, task_key: str) -> None:
        self.delete_flag(f"checkpoint:{project_id}:{task_key}")

    # -- Events --

    def insert_event(self, row: dict[str, Any]) -> bool:
        """Insert idempotently by event_id. Returns True if newly inserted, False if identical duplicate."""
        details_json = json.dumps(redact_value(row["details"]), ensure_ascii=False, sort_keys=True)
        with self._lock:
            existing = self._conn.execute(
                "SELECT schema_version, operation_id, project_id, run_id, component, stage, state, "
                "task_key, task_version, attempt, details_json FROM events WHERE event_id = ?",
                (row["event_id"],),
            ).fetchone()
            if existing is not None:
                same = (
                    existing["schema_version"] == row["schema_version"]
                    and existing["operation_id"] == row["operation_id"]
                    and existing["project_id"] == row["project_id"]
                    and existing["run_id"] == row["run_id"]
                    and existing["component"] == row["component"]
                    and existing["stage"] == row["stage"]
                    and existing["state"] == row["state"]
                    and existing["task_key"] == row["task_key"]
                    and existing["task_version"] == row["task_version"]
                    and existing["attempt"] == row["attempt"]
                    and existing["details_json"] == details_json
                )
                if not same:
                    raise ValueError(f"conflicting event for event_id={row['event_id']}")
                return False
            self._conn.execute(
                "INSERT INTO events(event_id, schema_version, operation_id, project_id, run_id, "
                "component, stage, state, task_key, task_version, attempt, occurred_at, details_json) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["event_id"],
                    row["schema_version"],
                    row["operation_id"],
                    row["project_id"],
                    row["run_id"],
                    row["component"],
                    row["stage"],
                    row["state"],
                    row["task_key"],
                    row["task_version"],
                    row["attempt"],
                    row["occurred_at"],
                    details_json,
                ),
            )
            self._conn.commit()
            return True

    def list_events(self, *, run_id: str | None = None, project_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM events {where} ORDER BY occurred_at DESC LIMIT ?",
                params,
            ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["details"] = json.loads(item.pop("details_json"))
            result.append(item)
        return result

    # -- Runs --

    @staticmethod
    def _sanitize_title(raw: str) -> str:
        text = str(raw or "").strip()
        if not text or contains_secrets(text):
            return ""
        return redact_text(text).strip()[:300]

    @staticmethod
    def _sanitize_ticket_url(raw: str) -> str:
        text = str(raw or "").strip()
        if not text or not text.startswith(("https://", "http://")) or contains_secrets(text):
            return ""
        return text[:500]

    def upsert_run(
        self,
        *,
        run_id: str,
        project_id: str,
        board_id: str,
        task_key: str,
        task_version: int,
        work_type: str = "bug",
        complexity: str = "medium",
        status: str,
        branch: str = "",
        repos: dict[str, Any] | None = None,
        pr_urls: dict[str, str] | None = None,
        diff_text: str = "",
        summary: str = "",
        task_title: str = "",
        ticket_url: str = "",
        sprint_id: str = "",
        tokens_used: int = 0,
        cost_usd: float = 0.0,
        is_backlog: bool | None = None,
        started_at: str = "",
        finished_at: str = "",
        duration_seconds_delta: float = 0.0,
    ) -> None:
        bl_val = 1 if is_backlog else 0
        bl_set = 1 if is_backlog is not None else 0
        clean_title = self._sanitize_title(task_title)
        clean_url = self._sanitize_ticket_url(ticket_url)
        clean_sprint = str(sprint_id or "").strip()[:80]
        now_iso = _now_iso()
        start_val = str(started_at or "").strip() or now_iso
        finish_val = str(finished_at or "").strip()
        dur_delta = max(0.0, float(duration_seconds_delta or 0.0))
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs(run_id, project_id, board_id, task_key, task_version, work_type, complexity, "
                "status, branch, repos_json, pr_urls_json, diff_text, summary, task_title, ticket_url, sprint_id, "
                "tokens_used, cost_usd, is_backlog, started_at, finished_at, duration_seconds, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET "
                "work_type=excluded.work_type, complexity=excluded.complexity, status=excluded.status, "
                "branch=CASE WHEN excluded.branch != '' THEN excluded.branch ELSE runs.branch END, "
                "repos_json=CASE WHEN excluded.repos_json != '{}' THEN excluded.repos_json ELSE runs.repos_json END, "
                "pr_urls_json=CASE WHEN excluded.pr_urls_json != '{}' THEN excluded.pr_urls_json ELSE runs.pr_urls_json END, "
                "diff_text=CASE WHEN excluded.diff_text != '' THEN excluded.diff_text ELSE runs.diff_text END, "
                "summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE runs.summary END, "
                "task_title=CASE WHEN excluded.task_title != '' THEN excluded.task_title ELSE runs.task_title END, "
                "ticket_url=CASE WHEN excluded.ticket_url != '' THEN excluded.ticket_url ELSE runs.ticket_url END, "
                "sprint_id=CASE WHEN excluded.sprint_id != '' THEN excluded.sprint_id ELSE runs.sprint_id END, "
                "tokens_used=MAX(runs.tokens_used, excluded.tokens_used), "
                "cost_usd=MAX(runs.cost_usd, excluded.cost_usd), "
                "is_backlog=CASE WHEN ? = 1 THEN excluded.is_backlog ELSE runs.is_backlog END, "
                "started_at=CASE WHEN runs.started_at != '' THEN runs.started_at ELSE excluded.started_at END, "
                "finished_at=CASE WHEN excluded.finished_at != '' THEN excluded.finished_at ELSE runs.finished_at END, "
                "duration_seconds=runs.duration_seconds + excluded.duration_seconds, "
                "updated_at=excluded.updated_at",
                (
                    run_id,
                    project_id,
                    board_id,
                    task_key,
                    task_version,
                    work_type,
                    complexity,
                    status,
                    branch,
                    json.dumps(redact_value(repos or {}), sort_keys=True),
                    json.dumps(redact_value(pr_urls or {}), sort_keys=True),
                    redact_value(diff_text),
                    redact_value(summary),
                    clean_title,
                    clean_url,
                    clean_sprint,
                    tokens_used,
                    cost_usd,
                    bl_val,
                    start_val,
                    finish_val,
                    dur_delta,
                    now_iso,
                    bl_set,
                ),
            )
            self._conn.commit()

    def finalize_run_metrics(
        self,
        run_id: str,
        *,
        duration_seconds_delta: float = 0.0,
        finished_at: str = "",
        tokens_used: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        """Accumulate active execution duration and flush authoritative spend without altering run status."""
        dur_delta = max(0.0, float(duration_seconds_delta or 0.0))
        fin = str(finished_at or "").strip() or _now_iso()
        toks = max(0, int(tokens_used or 0))
        cost = max(0.0, float(cost_usd or 0.0))
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET "
                "duration_seconds = duration_seconds + ?, "
                "finished_at = CASE WHEN ? != '' THEN ? ELSE finished_at END, "
                "tokens_used = MAX(tokens_used, ?), "
                "cost_usd = MAX(cost_usd, ?) "
                "WHERE run_id = ?",
                (dur_delta, fin, fin, toks, cost, run_id),
            )
            self._conn.commit()

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return self._decode_run(row)

    def list_runs(self, *, project_id: str | None = None, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM runs {where} ORDER BY updated_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def list_runs_for_task(self, project_id: str, task_key: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id, project_id, board_id, task_key, task_version, work_type, complexity, "
                "status, branch, repos_json, pr_urls_json, summary, task_title, ticket_url, "
                "board_status, board_synced_at, sprint_id, tokens_used, cost_usd, is_backlog, "
                "started_at, finished_at, duration_seconds, updated_at "
                "FROM runs WHERE project_id = ? AND task_key = ? "
                "ORDER BY updated_at DESC, task_version DESC LIMIT ?",
                (project_id, task_key, limit),
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def list_tasks_for_board_sync(self, *, limit: int = 40) -> list[tuple[str, str]]:
        """Return distinct (project_id, task_key) whose latest run is not running and not yet closed on board."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.project_id, r.task_key, r.status, r.board_status, r.updated_at "
                "FROM runs r "
                "INNER JOIN ("
                "  SELECT project_id, task_key, MAX(updated_at) AS max_u "
                "  FROM runs GROUP BY project_id, task_key"
                ") m ON r.project_id = m.project_id AND r.task_key = m.task_key AND r.updated_at = m.max_u "
                "ORDER BY r.updated_at DESC"
            ).fetchall()
        seen: set[tuple[str, str]] = set()
        out: list[tuple[str, str]] = []
        for r in rows:
            key = (str(r["project_id"]), str(r["task_key"]))
            if key in seen:
                continue
            seen.add(key)
            if str(r["status"]) == "running":
                continue
            if str(r["board_status"] or "").strip().lower() in TERMINAL_BOARD_STATUSES:
                continue
            out.append(key)
            if len(out) >= limit:
                break
        return out

    def sync_task_board_state(
        self,
        project_id: str,
        task_key: str,
        *,
        board_status: str = "",
        task_title: str = "",
        ticket_url: str = "",
        sprint_id: str = "",
    ) -> int:
        clean_bs = redact_text(str(board_status or "")).strip()[:80]
        clean_title = self._sanitize_title(task_title)
        clean_url = self._sanitize_ticket_url(ticket_url)
        clean_sprint = str(sprint_id or "").strip()[:80]
        now = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE runs SET "
                "board_status = CASE WHEN ? != '' THEN ? ELSE board_status END, "
                "board_synced_at = CASE WHEN ? != '' THEN ? ELSE board_synced_at END, "
                "task_title = CASE WHEN ? != '' THEN ? ELSE task_title END, "
                "ticket_url = CASE WHEN ? != '' THEN ? ELSE ticket_url END, "
                "sprint_id = CASE WHEN ? != '' THEN ? ELSE sprint_id END "
                "WHERE project_id = ? AND task_key = ?",
                (
                    clean_bs,
                    clean_bs,
                    clean_bs,
                    now,
                    clean_title,
                    clean_title,
                    clean_url,
                    clean_url,
                    clean_sprint,
                    clean_sprint,
                    project_id,
                    task_key,
                ),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def upsert_board_sprints(self, board_id: str, sprints: list[Any]) -> int:
        now = _now_iso()
        count = 0
        with self._lock:
            for sp in sprints:
                sid = str(getattr(sp, "id", "") or (sp.get("id") if isinstance(sp, dict) else "")).strip()
                if not sid:
                    continue
                name = str(getattr(sp, "name", "") or (sp.get("name") if isinstance(sp, dict) else "")).strip()[:160]
                status = str(getattr(sp, "status", "") or (sp.get("status") if isinstance(sp, dict) else "")).strip().lower()[:32]
                start_day = str(getattr(sp, "start_day", "") or (sp.get("start_day") if isinstance(sp, dict) else "")).strip()[:32]
                end_day = str(getattr(sp, "end_day", "") or (sp.get("end_day") if isinstance(sp, dict) else "")).strip()[:32]
                self._conn.execute(
                    "INSERT INTO board_sprints(board_id, sprint_id, name, status, start_day, end_day, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(board_id, sprint_id) DO UPDATE SET "
                    "name = excluded.name, status = excluded.status, "
                    "start_day = CASE WHEN excluded.start_day != '' THEN excluded.start_day ELSE board_sprints.start_day END, "
                    "end_day = CASE WHEN excluded.end_day != '' THEN excluded.end_day ELSE board_sprints.end_day END, "
                    "updated_at = excluded.updated_at",
                    (board_id, sid, name, status, start_day, end_day, now),
                )
                count += 1
            self._conn.commit()
        return count

    def list_board_sprints(self, *, board_id: str | None = None) -> dict[str, list[dict[str, Any]]]:
        clauses = []
        params: list[Any] = []
        if board_id:
            clauses.append("board_id = ?")
            params.append(board_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT board_id, sprint_id, name, status, start_day, end_day, updated_at "
                f"FROM board_sprints {where} ORDER BY start_day DESC, sprint_id DESC",
                params,
            ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            item = dict(r)
            out.setdefault(str(item["board_id"]), []).append(item)
        return out

    def list_tasks_missing_title(self, *, limit: int = 50) -> list[tuple[str, str]]:
        """Return distinct (project_id, task_key) whose runs have empty task_title (excluding secret-rejected tasks)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.project_id, r.task_key, MAX(r.updated_at) AS last_at "
                "FROM runs r "
                "GROUP BY r.project_id, r.task_key "
                "HAVING MAX(CASE WHEN r.task_title != '' THEN 1 ELSE 0 END) = 0 "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM events e "
                "  WHERE e.project_id = r.project_id AND e.task_key = r.task_key "
                "  AND e.stage = 'intake_sanitize' AND e.state = 'rejected'"
                ") "
                "ORDER BY last_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [(str(r["project_id"]), str(r["task_key"])) for r in rows]

    def backfill_task_metadata(
        self,
        project_id: str,
        task_key: str,
        *,
        task_title: str = "",
        ticket_url: str = "",
    ) -> int:
        clean_title = self._sanitize_title(task_title)
        clean_url = self._sanitize_ticket_url(ticket_url)
        if not clean_title and not clean_url:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "UPDATE runs SET "
                "task_title = CASE WHEN ? != '' AND task_title = '' THEN ? ELSE task_title END, "
                "ticket_url = CASE WHEN ? != '' AND ticket_url = '' THEN ? ELSE ticket_url END "
                "WHERE project_id = ? AND task_key = ? AND (task_title = '' OR ticket_url = '')",
                (clean_title, clean_title, clean_url, clean_url, project_id, task_key),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def list_all_runs_summary(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT run_id, project_id, board_id, task_key, task_version, work_type, complexity, "
                f"status, branch, repos_json, pr_urls_json, summary, task_title, ticket_url, "
                f"board_status, board_synced_at, sprint_id, tokens_used, cost_usd, is_backlog, "
                f"started_at, finished_at, duration_seconds, updated_at "
                f"FROM runs {where} ORDER BY updated_at DESC, task_version DESC",
                params,
            ).fetchall()
        return [self._decode_run(r) for r in rows]

    def get_latest_events_for_runs(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        unique_ids = [rid for rid in dict.fromkeys(run_ids) if rid]
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT run_id, stage, state, occurred_at FROM events "
                f"WHERE run_id IN ({placeholders}) ORDER BY occurred_at DESC",
                unique_ids,
            ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            rid = str(r["run_id"])
            if rid not in latest:
                latest[rid] = {
                    "stage": str(r["stage"]),
                    "state": str(r["state"]),
                    "occurred_at": str(r["occurred_at"]),
                }
        return latest

    def get_delivery_events_for_runs(self, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Return chronological delivery/verification events (stage_verify, ui_stage_verify, auto_merge, pr_merged, post_merge_check, ui_post_merge, auto_revert) per run."""
        unique_ids = [rid for rid in dict.fromkeys(run_ids) if rid]
        if not unique_ids:
            return {}
        out: dict[str, list[dict[str, Any]]] = {}
        stages = (
            "stage_verify",
            "ui_stage_verify",
            "auto_merge",
            "pr_merged",
            "post_merge_check",
            "ui_post_merge",
            "auto_revert",
        )
        stage_ph = ",".join("?" for _ in stages)
        with self._lock:
            for i in range(0, len(unique_ids), 400):
                chunk = unique_ids[i : i + 400]
                run_ph = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT run_id, stage, state, occurred_at, details_json FROM events "
                    f"WHERE run_id IN ({run_ph}) AND stage IN ({stage_ph}) "
                    f"ORDER BY occurred_at ASC, rowid ASC",
                    [*chunk, *stages],
                ).fetchall()
                for r in rows:
                    rid = str(r["run_id"])
                    raw_det = r["details_json"]
                    try:
                        det = json.loads(raw_det) if raw_det else {}
                        if not isinstance(det, dict):
                            det = {}
                    except Exception:
                        det = {}
                    out.setdefault(rid, []).append(
                        {
                            "stage": str(r["stage"]),
                            "state": str(r["state"]),
                            "occurred_at": str(r["occurred_at"]),
                            "details": det,
                        }
                    )
        return out

    def record_board_poll(self, project_id: str, *, board_id: str, pending: int, keys: list[str], state: str = "confirmed") -> None:
        """Persist latest board poll snapshot in runtime_flags (avoiding append-only events table bloat)."""
        payload = {
            "occurred_at": _now_iso(),
            "state": state,
            "board_id": board_id,
            "pending": int(pending),
            "keys": [str(k) for k in keys[:20]],
        }
        self.set_flag(f"last_poll:{project_id}", json.dumps(payload, ensure_ascii=False, sort_keys=True))

    def get_latest_board_polls(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            flag_rows = self._conn.execute(
                "SELECT flag_key, flag_value FROM runtime_flags WHERE flag_key LIKE 'last_poll:%'"
            ).fetchall()
        for r in flag_rows:
            pid = str(r["flag_key"])[len("last_poll:"):]
            if not pid:
                continue
            try:
                data = json.loads(str(r["flag_value"]))
            except Exception:
                continue
            if isinstance(data, dict):
                raw_keys = data.get("keys")
                keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
                out[pid] = {
                    "occurred_at": str(data.get("occurred_at") or ""),
                    "state": str(data.get("state") or "confirmed"),
                    "pending": int(data.get("pending", len(keys))),
                    "keys": keys[:20],
                }
        # Fallback for historical events recorded before runtime_flags storage
        with self._lock:
            rows = self._conn.execute(
                "SELECT project_id, occurred_at, state, details_json FROM events "
                "WHERE stage = 'board_poll' AND project_id != '' "
                "ORDER BY occurred_at DESC LIMIT 200"
            ).fetchall()
        for r in rows:
            pid = str(r["project_id"])
            if pid in out:
                continue
            details = json.loads(r["details_json"])
            raw_keys = details.get("keys") if isinstance(details, dict) else None
            keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
            pending = int(details.get("pending", len(keys))) if isinstance(details, dict) else len(keys)
            out[pid] = {
                "occurred_at": str(r["occurred_at"]),
                "state": str(r["state"]),
                "pending": pending,
                "keys": keys[:20],
            }
        return out

    @staticmethod
    def _decode_run(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["repos"] = json.loads(item.pop("repos_json"))
        item["pr_urls"] = json.loads(item.pop("pr_urls_json"))
        return item

    # -- Budgets --

    def add_budget_usage(
        self,
        day: str,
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
        with self._lock:
            self._conn.execute(
                "INSERT INTO budget_usage("
                "day, project_id, run_id, tokens, cost_usd, model, provider, tier, stage, "
                "input_tokens, output_tokens, duration_ms, recorded_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    day,
                    project_id,
                    run_id,
                    tokens,
                    cost_usd,
                    str(model or "")[:120],
                    str(provider or "")[:60],
                    str(tier or "")[:60],
                    str(stage or "")[:60],
                    int(input_tokens or 0),
                    int(output_tokens or 0),
                    max(0, int(duration_ms or 0)),
                    _now_iso(),
                ),
            )
            self._conn.commit()

    def resolve_run_durations(self, run_rows: list[dict[str, Any]]) -> dict[str, tuple[float, bool]]:
        """Resolve (duration_seconds, is_estimated) for each run, using gap-segmented fallback when unrecorded."""
        resolved: dict[str, tuple[float, bool]] = {}
        missing_ids: list[str] = []
        for r in run_rows:
            rid = str(r.get("run_id") or "")
            if not rid or rid in resolved:
                continue
            recorded = float(r.get("duration_seconds") or 0.0)
            if recorded > 0.0:
                resolved[rid] = (round(recorded, 1), False)
            else:
                missing_ids.append(rid)

        if not missing_ids:
            return resolved

        pts_by_run: dict[str, list[datetime]] = {rid: [] for rid in missing_ids}
        llm_ms_by_run: dict[str, int] = {rid: 0 for rid in missing_ids}
        # Batch in chunks of 400 to stay comfortably under SQLite bind-parameter limits
        with self._lock:
            for start in range(0, len(missing_ids), 400):
                chunk = missing_ids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                ev_rows = self._conn.execute(
                    f"SELECT run_id, stage, occurred_at FROM events WHERE run_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for er in ev_rows:
                    if str(er["stage"] or "") in _NON_EXEC_EVENT_STAGES:
                        continue
                    ts = _parse_iso_ts(str(er["occurred_at"] or ""))
                    if ts is not None:
                        pts_by_run[str(er["run_id"])].append(ts)

                bu_rows = self._conn.execute(
                    f"SELECT run_id, stage, recorded_at, duration_ms FROM budget_usage WHERE run_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for br in bu_rows:
                    if str(br["stage"] or "") in _DIALOG_BUDGET_STAGES:
                        continue
                    rid = str(br["run_id"])
                    ts = _parse_iso_ts(str(br["recorded_at"] or ""))
                    if ts is not None:
                        pts_by_run[rid].append(ts)
                    llm_ms_by_run[rid] += max(0, int(br["duration_ms"] or 0))

        for rid in missing_ids:
            pts = sorted(pts_by_run[rid])
            span = 0.0
            for idx in range(1, len(pts)):
                dt = (pts[idx] - pts[idx - 1]).total_seconds()
                if 0.0 < dt <= _HIST_GAP_CAP_SECONDS:
                    span += dt
            if span <= 0.0 and llm_ms_by_run[rid] > 0:
                span = llm_ms_by_run[rid] / 1000.0
            resolved[rid] = (round(span, 1), span > 0.0)
        return resolved

    def get_statistics(
        self,
        *,
        since_day: str | None = None,
        project_id: str | None = None,
        include_zero_cost_runs: bool = True,
    ) -> dict[str, Any]:
        bu_clauses: list[str] = []
        bu_params: list[Any] = []
        if since_day:
            bu_clauses.append("b.day >= ?")
            bu_params.append(since_day)
        if project_id:
            bu_clauses.append("b.project_id = ?")
            bu_params.append(project_id)
        bu_where = ("WHERE " + " AND ".join(bu_clauses)) if bu_clauses else ""

        run_clauses: list[str] = []
        run_params: list[Any] = []
        if since_day:
            run_clauses.append("substr(COALESCE(NULLIF(started_at, ''), updated_at), 1, 10) >= ?")
            run_params.append(since_day)
        if project_id:
            run_clauses.append("project_id = ?")
            run_params.append(project_id)
        run_where = ("WHERE " + " AND ".join(run_clauses)) if run_clauses else ""

        dlg_clauses: list[str] = []
        dlg_params: list[Any] = []
        if since_day:
            dlg_clauses.append("substr(started_at, 1, 10) >= ?")
            dlg_params.append(since_day)
        if project_id:
            dlg_clauses.append("project_id = ?")
            dlg_params.append(project_id)
        dlg_where = ("WHERE " + " AND ".join(dlg_clauses)) if dlg_clauses else ""

        with self._lock:
            rows = self._conn.execute(
                f"SELECT b.day, b.project_id, b.run_id, b.tokens, b.cost_usd, "
                f"b.model, b.provider, b.tier, b.stage, b.input_tokens, b.output_tokens, b.duration_ms, "
                f"r.task_key AS run_task_key, r.task_title, r.status, r.work_type, r.complexity, "
                f"ds.session_id AS dlg_session_id, ds.task_key AS dlg_task_key "
                f"FROM budget_usage b "
                f"LEFT JOIN runs r ON r.run_id = b.run_id "
                f"LEFT JOIN dialog_sessions ds ON ('dialog:' || ds.session_id) = b.run_id "
                f"{bu_where}",
                bu_params,
            ).fetchall()

            if include_zero_cost_runs:
                period_run_rows = [
                    dict(r)
                    for r in self._conn.execute(
                        f"SELECT run_id, project_id, task_key, task_title, work_type, complexity, "
                        f"status, board_status, tokens_used, cost_usd, started_at, finished_at, "
                        f"duration_seconds, updated_at FROM runs {run_where}",
                        run_params,
                    ).fetchall()
                ]
            else:
                period_run_rows = []
            run_map: dict[str, dict[str, Any]] = {str(r["run_id"]): r for r in period_run_rows}

            # Ensure runs referenced by period budget_usage are also present in run_map
            extra_run_ids = sorted(
                {
                    str(r["run_id"])
                    for r in rows
                    if r["run_task_key"] and str(r["run_id"]) not in run_map
                }
            )
            if extra_run_ids:
                for start in range(0, len(extra_run_ids), 400):
                    chunk = extra_run_ids[start : start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    extra_rows = self._conn.execute(
                        f"SELECT run_id, project_id, task_key, task_title, work_type, complexity, "
                        f"status, board_status, tokens_used, cost_usd, started_at, finished_at, "
                        f"duration_seconds, updated_at FROM runs WHERE run_id IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for er in extra_rows:
                        item = dict(er)
                        run_map[str(item["run_id"])] = item
                        period_run_rows.append(item)

            dlg_sessions = [
                dict(r)
                for r in self._conn.execute(
                    f"SELECT session_id, project_id, task_key, started_at, last_synced_at, closed_at, "
                    f"cost_usd, total_tokens FROM dialog_sessions {dlg_where}",
                    dlg_params,
                ).fetchall()
            ]

        run_durations = self.resolve_run_durations(period_run_rows)

        total_cost = 0.0
        total_tokens = 0
        total_in = 0
        total_out = 0
        total_calls = len(rows)
        total_llm_ms = 0
        dialog_cost_total = 0.0
        dialog_tokens_total = 0
        by_model: dict[tuple[str, str, str], dict[str, Any]] = {}
        by_task: dict[tuple[str, str], dict[str, Any]] = {}
        by_project: dict[str, dict[str, Any]] = {}
        by_day: dict[str, dict[str, Any]] = {}
        by_stage: dict[str, dict[str, Any]] = {}
        proj_tasks: dict[str, set[str]] = {}
        all_tasks: set[tuple[str, str]] = set()
        run_cost_in_period: dict[str, float] = {}

        def _ensure_project(pid: str) -> dict[str, Any]:
            p_entry = by_project.get(pid)
            if p_entry is None:
                p_entry = {
                    "project_id": pid,
                    "cost_usd": 0.0,
                    "tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "calls": 0,
                    "tasks_count": 0,
                    "runs_count": 0,
                    "completed_tasks_count": 0,
                    "failed_runs_count": 0,
                    "success_rate_pct": 0.0,
                    "duration_seconds": 0.0,
                    "duration_share_pct": 0.0,
                    "avg_cost_per_task_usd": 0.0,
                    "avg_duration_per_task_seconds": 0.0,
                    "dialog_cost_usd": 0.0,
                }
                by_project[pid] = p_entry
            return p_entry

        def _ensure_task(pid: str, tk: str, *, title: str = "", st: str = "", wt: str = "", comp: str = "") -> dict[str, Any]:
            tkey = (pid, tk)
            t_entry = by_task.get(tkey)
            if t_entry is None:
                t_entry = {
                    "project_id": pid,
                    "task_key": tk,
                    "task_title": title,
                    "status": st,
                    "work_type": wt,
                    "complexity": comp,
                    "attempts_count": 0,
                    "cost_usd": 0.0,
                    "tokens": 0,
                    "calls": 0,
                    "duration_seconds": 0.0,
                    "duration_share_pct": 0.0,
                    "avg_duration_per_attempt_seconds": 0.0,
                    "llm_duration_seconds": 0.0,
                    "dialog_cost_usd": 0.0,
                    "dialog_tokens": 0,
                    "duration_estimated": False,
                }
                by_task[tkey] = t_entry
            else:
                if not t_entry["task_title"] and title:
                    t_entry["task_title"] = title
                if not t_entry["status"] and st:
                    t_entry["status"] = st
                if not t_entry["work_type"] and wt:
                    t_entry["work_type"] = wt
                if not t_entry["complexity"] and comp:
                    t_entry["complexity"] = comp
            return t_entry

        def _ensure_day(day: str) -> dict[str, Any]:
            d_entry = by_day.get(day)
            if d_entry is None:
                d_entry = {
                    "day": day,
                    "cost_usd": 0.0,
                    "tokens": 0,
                    "calls": 0,
                    "runs_count": 0,
                    "tasks_count": 0,
                    "completed_tasks_count": 0,
                    "duration_seconds": 0.0,
                }
                by_day[day] = d_entry
            return d_entry

        for r in rows:
            pid = str(r["project_id"] or "")
            rid = str(r["run_id"] or "")
            run_tk = str(r["run_task_key"] or "").strip()
            dlg_tk = str(r["dlg_task_key"] or "").strip()
            is_dlg_session = bool(r["dlg_session_id"])
            raw_stage = str(r["stage"] or "").strip()
            is_dialog_usage = is_dlg_session or raw_stage in _DIALOG_BUDGET_STAGES or rid == "panel-chat"

            if run_tk:
                tk = run_tk
            elif dlg_tk:
                tk = dlg_tk
            elif pid == "__panel__" and is_dialog_usage:
                tk = "(panel dialog)"
            elif is_dlg_session:
                tk = "(project dialog)"
            else:
                tk = "(system/other)"

            title = str(r["task_title"] or "")
            st = str(r["status"] or "")
            wt = str(r["work_type"] or "")
            comp = str(r["complexity"] or "")
            cost = float(r["cost_usd"] or 0.0)
            toks = int(r["tokens"] or 0)
            in_toks = int(r["input_tokens"] or 0)
            out_toks = int(r["output_tokens"] or 0)
            dur_ms = max(0, int(r["duration_ms"] or 0))
            day = str(r["day"] or "")
            raw_model = str(r["model"] or "").strip()
            raw_prov = str(r["provider"] or "").strip()
            raw_tier = str(r["tier"] or "").strip()

            total_cost += cost
            total_tokens += toks
            total_in += in_toks
            total_out += out_toks
            total_llm_ms += dur_ms
            if is_dialog_usage:
                dialog_cost_total += cost
                dialog_tokens_total += toks
            if run_tk and rid:
                run_cost_in_period[rid] = run_cost_in_period.get(rid, 0.0) + cost

            if tk not in ("(system/other)", "(project dialog)", "(panel dialog)"):
                all_tasks.add((pid, tk))
                proj_tasks.setdefault(pid, set()).add(tk)

            mkey = (raw_model or "(legacy)", raw_prov, raw_tier)
            m_entry = by_model.get(mkey)
            if m_entry is None:
                m_entry = {
                    "model": raw_model or "(legacy)",
                    "provider": raw_prov,
                    "tier": raw_tier,
                    "legacy": not bool(raw_model),
                    "cost_usd": 0.0,
                    "tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "calls": 0,
                    "duration_seconds": 0.0,
                }
                by_model[mkey] = m_entry
            m_entry["cost_usd"] += cost
            m_entry["tokens"] += toks
            m_entry["input_tokens"] += in_toks
            m_entry["output_tokens"] += out_toks
            m_entry["calls"] += 1
            m_entry["duration_seconds"] += dur_ms / 1000.0

            st_key = raw_stage or "(legacy)"
            st_entry = by_stage.get(st_key)
            if st_entry is None:
                st_entry = {
                    "stage": st_key,
                    "legacy": not bool(raw_stage),
                    "cost_usd": 0.0,
                    "tokens": 0,
                    "calls": 0,
                    "duration_seconds": 0.0,
                }
                by_stage[st_key] = st_entry
            st_entry["cost_usd"] += cost
            st_entry["tokens"] += toks
            st_entry["calls"] += 1
            st_entry["duration_seconds"] += dur_ms / 1000.0

            t_entry = _ensure_task(pid, tk, title=title, st=st, wt=wt, comp=comp)
            t_entry["cost_usd"] += cost
            t_entry["tokens"] += toks
            t_entry["calls"] += 1
            t_entry["llm_duration_seconds"] += dur_ms / 1000.0
            if is_dialog_usage:
                t_entry["dialog_cost_usd"] += cost
                t_entry["dialog_tokens"] += toks

            p_entry = _ensure_project(pid)
            p_entry["cost_usd"] += cost
            p_entry["tokens"] += toks
            p_entry["input_tokens"] += in_toks
            p_entry["output_tokens"] += out_toks
            p_entry["calls"] += 1
            if is_dialog_usage:
                p_entry["dialog_cost_usd"] += cost

            if day:
                d_entry = _ensure_day(day)
                d_entry["cost_usd"] += cost
                d_entry["tokens"] += toks
                d_entry["calls"] += 1

        # Aggregate run outcomes & active execution durations
        total_duration = 0.0
        duration_estimated_runs = 0
        merged_runs_count = 0
        published_runs_count = 0
        failed_runs_count = 0
        by_status: dict[str, dict[str, Any]] = {}
        status_tasks: dict[str, set[tuple[str, str]]] = {}
        day_tasks: dict[str, set[tuple[str, str]]] = {}
        day_completed_tasks: dict[str, set[tuple[str, str]]] = {}
        # Track latest run status per (project_id, task_key) for completion/success-rate stats
        task_latest_run: dict[tuple[str, str], dict[str, Any]] = {}

        for r in period_run_rows:
            rid = str(r["run_id"])
            pid = str(r["project_id"] or "")
            tk = str(r["task_key"] or "").strip()
            st = str(r["status"] or "").strip().lower() or "unknown"
            bs = str(r["board_status"] or "").strip().lower()
            wt = str(r["work_type"] or "")
            comp = str(r["complexity"] or "")
            title = str(r["task_title"] or "")
            dur_s, is_est = run_durations.get(rid, (0.0, False))
            total_duration += dur_s
            if is_est:
                duration_estimated_runs += 1
            if st == "merged":
                merged_runs_count += 1
            if st == "published":
                published_runs_count += 1
            if st in _FAILED_RUN_STATUSES:
                failed_runs_count += 1

            r_day = str(r.get("started_at") or r.get("updated_at") or "")[:10]
            r_cost = run_cost_in_period.get(rid, 0.0)

            p_entry = _ensure_project(pid)
            p_entry["runs_count"] += 1
            p_entry["duration_seconds"] += dur_s
            if st in _FAILED_RUN_STATUSES:
                p_entry["failed_runs_count"] += 1

            if tk:
                all_tasks.add((pid, tk))
                proj_tasks.setdefault(pid, set()).add(tk)
                t_entry = _ensure_task(pid, tk, title=title, st=st, wt=wt, comp=comp)
                t_entry["attempts_count"] += 1
                t_entry["duration_seconds"] += dur_s
                if is_est:
                    t_entry["duration_estimated"] = True

                prev = task_latest_run.get((pid, tk))
                if prev is None or str(r.get("updated_at") or "") >= str(prev.get("updated_at") or ""):
                    task_latest_run[(pid, tk)] = r
                    t_entry["status"] = st
                    if title:
                        t_entry["task_title"] = title

            st_bucket = by_status.get(st)
            if st_bucket is None:
                st_bucket = {
                    "status": st,
                    "runs_count": 0,
                    "tasks_count": 0,
                    "cost_usd": 0.0,
                    "duration_seconds": 0.0,
                }
                by_status[st] = st_bucket
            st_bucket["runs_count"] += 1
            st_bucket["cost_usd"] += r_cost
            st_bucket["duration_seconds"] += dur_s
            if tk:
                status_tasks.setdefault(st, set()).add((pid, tk))

            if r_day:
                d_entry = _ensure_day(r_day)
                d_entry["runs_count"] += 1
                d_entry["duration_seconds"] += dur_s
                if tk:
                    day_tasks.setdefault(r_day, set()).add((pid, tk))
                    if st in _COMPLETED_RUN_STATUSES or (bs and bs in TERMINAL_BOARD_STATUSES):
                        day_completed_tasks.setdefault(r_day, set()).add((pid, tk))

        # Task completion & success rate metrics
        completed_tasks_total = 0
        terminal_tasks_total = 0
        proj_completed: dict[str, int] = {}
        proj_terminal: dict[str, int] = {}
        for (pid, _tk), latest_r in task_latest_run.items():
            st = str(latest_r.get("status") or "").strip().lower()
            bs = str(latest_r.get("board_status") or "").strip().lower()
            is_completed = st in _COMPLETED_RUN_STATUSES or (bool(bs) and bs in TERMINAL_BOARD_STATUSES)
            if is_completed:
                completed_tasks_total += 1
                terminal_tasks_total += 1
                proj_completed[pid] = proj_completed.get(pid, 0) + 1
                proj_terminal[pid] = proj_terminal.get(pid, 0) + 1
            elif st not in _IN_FLIGHT_RUN_STATUSES:
                terminal_tasks_total += 1
                proj_terminal[pid] = proj_terminal.get(pid, 0) + 1

        # Interactive dialog session duration (kept separate from autonomous run time)
        dialog_duration_seconds = 0.0
        for ds in dlg_sessions:
            t0 = _parse_iso_ts(str(ds.get("started_at") or ""))
            t1 = _parse_iso_ts(str(ds.get("closed_at") or ds.get("last_synced_at") or ""))
            if t0 is not None and t1 is not None and t1 > t0:
                dialog_duration_seconds += (t1 - t0).total_seconds()

        def _finalize_list(entries: list[dict[str, Any]], *, limit: int | None = None, sort_by_runs: bool = False) -> list[dict[str, Any]]:
            if sort_by_runs:
                entries.sort(key=lambda x: (-int(x.get("runs_count", 0)), -float(x.get("cost_usd", 0.0)), -float(x.get("duration_seconds", 0.0))))
            else:
                entries.sort(key=lambda x: (-float(x.get("cost_usd", 0.0)), -float(x.get("duration_seconds", 0.0)), -int(x.get("tokens", 0))))
            if limit is not None:
                entries = entries[:limit]
            for e in entries:
                c = float(e.get("cost_usd", 0.0))
                e["cost_usd"] = round(c, 6)
                e["share_pct"] = round((c / total_cost * 100.0) if total_cost > 0 else 0.0, 1)
                if "duration_seconds" in e:
                    d = float(e["duration_seconds"])
                    e["duration_seconds"] = round(d, 1)
                    if "duration_share_pct" in e:
                        e["duration_share_pct"] = round((d / total_duration * 100.0) if total_duration > 0 else 0.0, 1)
            return entries

        for pid, p_entry in by_project.items():
            t_cnt = len(proj_tasks.get(pid, set()))
            p_entry["tasks_count"] = t_cnt
            p_comp = proj_completed.get(pid, 0)
            p_term = proj_terminal.get(pid, 0)
            p_entry["completed_tasks_count"] = p_comp
            p_entry["success_rate_pct"] = round((p_comp / p_term * 100.0) if p_term > 0 else 0.0, 1)
            p_entry["avg_cost_per_task_usd"] = round((float(p_entry["cost_usd"]) / t_cnt) if t_cnt > 0 else 0.0, 6)
            p_entry["avg_duration_per_task_seconds"] = round((float(p_entry["duration_seconds"]) / t_cnt) if t_cnt > 0 else 0.0, 1)
            p_entry["dialog_cost_usd"] = round(float(p_entry["dialog_cost_usd"]), 6)

        real_task_durations: list[float] = []
        for (_pid, tk), t_entry in by_task.items():
            att = int(t_entry["attempts_count"])
            t_entry["avg_duration_per_attempt_seconds"] = round((float(t_entry["duration_seconds"]) / att) if att > 0 else 0.0, 1)
            t_entry["llm_duration_seconds"] = round(float(t_entry["llm_duration_seconds"]), 1)
            t_entry["dialog_cost_usd"] = round(float(t_entry["dialog_cost_usd"]), 6)
            if tk not in ("(system/other)", "(project dialog)", "(panel dialog)") and float(t_entry["duration_seconds"]) > 0.0:
                real_task_durations.append(float(t_entry["duration_seconds"]))

        for m_entry in by_model.values():
            calls_n = int(m_entry["calls"])
            m_entry["avg_cost_per_call_usd"] = round((float(m_entry["cost_usd"]) / calls_n) if calls_n > 0 else 0.0, 6)
            m_entry["avg_call_duration_seconds"] = round((float(m_entry["duration_seconds"]) / calls_n) if calls_n > 0 else 0.0, 2)

        for st, st_bucket in by_status.items():
            st_bucket["tasks_count"] = len(status_tasks.get(st, set()))
            st_bucket["duration_share_pct"] = 0.0

        days_list = sorted(by_day.values(), key=lambda x: str(x["day"]), reverse=True)[:31]
        for d_entry in days_list:
            d_key = str(d_entry["day"])
            d_entry["cost_usd"] = round(float(d_entry["cost_usd"]), 6)
            d_entry["duration_seconds"] = round(float(d_entry["duration_seconds"]), 1)
            d_entry["tasks_count"] = len(day_tasks.get(d_key, set()))
            d_entry["completed_tasks_count"] = len(day_completed_tasks.get(d_key, set()))

        tasks_cnt = len(all_tasks)
        runs_cnt = len(period_run_rows)
        real_task_durations.sort()
        if real_task_durations:
            mid = len(real_task_durations) // 2
            if len(real_task_durations) % 2 == 1:
                median_task_dur = real_task_durations[mid]
            else:
                median_task_dur = (real_task_durations[mid - 1] + real_task_durations[mid]) / 2.0
        else:
            median_task_dur = 0.0

        return {
            "totals": {
                "cost_usd": round(total_cost, 6),
                "tokens": total_tokens,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "calls": total_calls,
                "tasks_count": tasks_cnt,
                "projects_count": len(by_project),
                "runs_count": runs_cnt,
                "completed_tasks_count": completed_tasks_total,
                "merged_runs_count": merged_runs_count,
                "published_runs_count": published_runs_count,
                "failed_runs_count": failed_runs_count,
                "success_rate_pct": round((completed_tasks_total / terminal_tasks_total * 100.0) if terminal_tasks_total > 0 else 0.0, 1),
                "duration_seconds": round(total_duration, 1),
                "avg_duration_per_run_seconds": round((total_duration / runs_cnt) if runs_cnt > 0 else 0.0, 1),
                "avg_duration_per_task_seconds": round((total_duration / tasks_cnt) if tasks_cnt > 0 else 0.0, 1),
                "median_duration_per_task_seconds": round(median_task_dur, 1),
                "llm_duration_seconds": round(total_llm_ms / 1000.0, 1),
                "avg_cost_per_task_usd": round((total_cost / tasks_cnt) if tasks_cnt > 0 else 0.0, 6),
                "avg_cost_per_run_usd": round((total_cost / runs_cnt) if runs_cnt > 0 else 0.0, 6),
                "avg_cost_per_completed_task_usd": round((total_cost / completed_tasks_total) if completed_tasks_total > 0 else 0.0, 6),
                "dialog_cost_usd": round(dialog_cost_total, 6),
                "dialog_tokens": dialog_tokens_total,
                "dialog_sessions_count": len(dlg_sessions),
                "dialog_duration_seconds": round(dialog_duration_seconds, 1),
                "duration_estimated_runs": duration_estimated_runs,
            },
            "by_model": _finalize_list(list(by_model.values())),
            "by_task": _finalize_list(list(by_task.values()), limit=50),
            "by_project": _finalize_list(list(by_project.values())),
            "by_day": days_list,
            "by_status": _finalize_list(list(by_status.values()), sort_by_runs=True),
            "by_stage": _finalize_list(list(by_stage.values())),
        }

    def get_cost_analytics(
        self,
        *,
        since_day: str | None = None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        return self.get_statistics(since_day=since_day, project_id=project_id, include_zero_cost_runs=False)

    def get_daily_usage(self, day: str, *, project_id: str | None = None) -> tuple[int, float]:
        with self._lock:
            if project_id is None:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(cost_usd), 0.0) FROM budget_usage WHERE day = ?",
                    (day,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(cost_usd), 0.0) "
                    "FROM budget_usage WHERE day = ? AND project_id = ?",
                    (day, project_id),
                ).fetchone()
            return int(row[0]), float(row[1])

    def get_run_usage(self, run_id: str) -> tuple[int, float]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(cost_usd), 0.0) FROM budget_usage WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return int(row[0]), float(row[1])

    # -- Approvals --

    def create_approval(self, approval_id: str, run_id: str, project_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = _now_iso()
        clean = redact_value(payload)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO approvals(approval_id, run_id, project_id, kind, payload_json, status, created_at) "
                "VALUES(?, ?, ?, ?, ?, 'pending', ?)",
                (approval_id, run_id, project_id, kind, json.dumps(clean, ensure_ascii=False, sort_keys=True), now),
            )
            self._conn.commit()
        return self.get_approval(approval_id)  # type: ignore[return-value]

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def list_approvals(self, *, status: str | None = "pending") -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM approvals WHERE status = ? ORDER BY created_at ASC", (status,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM approvals ORDER BY created_at DESC LIMIT 100").fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item.pop("payload_json"))
            out.append(item)
        return out

    def decide_approval(self, approval_id: str, status: str, decided_by: str) -> dict[str, Any] | None:
        if status not in ("approved", "rejected"):
            raise ValueError("approval status must be approved or rejected")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ? "
                "WHERE approval_id = ? AND status = 'pending'",
                (status, decided_by, _now_iso(), approval_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return self.get_approval(approval_id)
        return self.get_approval(approval_id)

    # -- Idempotency --

    def get_idempotency(self, idem_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT command, response_json FROM idempotency_keys WHERE idem_key = ?", (idem_key,)
            ).fetchone()
        if row is None:
            return None
        return {"command": row["command"], "response": json.loads(row["response_json"])}

    def save_idempotency(self, idem_key: str, command: str, response: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys(idem_key, command, response_json, created_at) "
                "VALUES(?, ?, ?, ?)",
                (idem_key, command, json.dumps(response, ensure_ascii=False, sort_keys=True), _now_iso()),
            )
            self._conn.commit()

    # -- Ideas inbox --

    def add_idea(self, idea_id: str, source: str, sender: str, text: str, *, project_id: str = "", ticket_key: str = "") -> dict[str, Any]:
        now = _now_iso()
        clean_text = redact_value(text)
        status = "ticketed" if ticket_key else "inbox"
        with self._lock:
            self._conn.execute(
                "INSERT INTO ideas(idea_id, source, sender, project_id, text, status, ticket_key, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (idea_id, source, sender, project_id, clean_text, status, ticket_key, now),
            )
            self._conn.commit()
        return {
            "idea_id": idea_id,
            "source": source,
            "sender": sender,
            "project_id": project_id,
            "text": clean_text,
            "status": status,
            "ticket_key": ticket_key,
            "created_at": now,
        }

    def update_idea_ticket(
        self,
        idea_id: str,
        *,
        project_id: str = "",
        ticket_key: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM ideas WHERE idea_id = ?", (idea_id,)).fetchone()
            if row is None:
                return None
            new_project = project_id or str(row["project_id"] or "")
            new_ticket = ticket_key or str(row["ticket_key"] or "")
            new_status = "ticketed" if new_ticket else str(row["status"] or "inbox")
            self._conn.execute(
                "UPDATE ideas SET project_id = ?, ticket_key = ?, status = ? WHERE idea_id = ?",
                (new_project, new_ticket, new_status, idea_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM ideas WHERE idea_id = ?", (idea_id,)).fetchone()
        return dict(updated) if updated is not None else None

    def list_ideas(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ideas ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # -- Monitor fingerprints --

    def get_fingerprint(self, fingerprint: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM monitor_fingerprints WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_fingerprint(
        self,
        *,
        fingerprint: str,
        project_id: str,
        monitor_name: str,
        count_delta: int,
        cooldown_until: float,
        status: str,
        ticket_key: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            existing = self.get_fingerprint(fingerprint)
            if existing is None:
                self._conn.execute(
                    "INSERT INTO monitor_fingerprints(fingerprint, project_id, monitor_name, first_seen, "
                    "last_seen, occurrence_count, ticket_key, cooldown_until, status) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (fingerprint, project_id, monitor_name, now, now, count_delta, ticket_key, cooldown_until, status),
                )
            else:
                self._conn.execute(
                    "UPDATE monitor_fingerprints SET last_seen = ?, occurrence_count = occurrence_count + ?, "
                    "cooldown_until = ?, status = ?, "
                    "ticket_key = CASE WHEN ? != '' THEN ? ELSE ticket_key END WHERE fingerprint = ?",
                    (now, count_delta, cooldown_until, status, ticket_key, ticket_key, fingerprint),
                )
            self._conn.commit()
        return self.get_fingerprint(fingerprint)  # type: ignore[return-value]

    def count_recent_fingerprints(
        self,
        project_id: str,
        since_iso: str,
        *,
        status: str | None = "ticketed",
        exclude_closed: bool = False,
    ) -> int:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT ticket_key FROM monitor_fingerprints WHERE project_id = ? AND first_seen >= ? AND status = ?",
                    (project_id, since_iso, status),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT ticket_key FROM monitor_fingerprints WHERE project_id = ? AND first_seen >= ?",
                    (project_id, since_iso),
                ).fetchall()
            if not exclude_closed:
                return len(rows)
            active = 0
            for r in rows:
                tk = str(r["ticket_key"] or "").strip()
                if not tk:
                    active += 1
                    continue
                latest = self._conn.execute(
                    "SELECT status, board_status FROM runs WHERE project_id = ? AND task_key = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (project_id, tk),
                ).fetchone()
                if latest is not None:
                    st = str(latest["status"] or "").strip().lower()
                    bs = str(latest["board_status"] or "").strip().lower()
                    if st in ("merged", "already_done", "obsolete") or bs in TERMINAL_BOARD_STATUSES:
                        continue
                active += 1
            return active

    # -- Supervisor helpers (events since timestamp & task dependencies) --

    def list_events_since(self, since_iso: str, *, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE occurred_at >= ? ORDER BY occurred_at DESC LIMIT ?",
                (since_iso, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["details"] = json.loads(item.pop("details_json"))
            out.append(item)
        return out

    def add_dependency(
        self,
        *,
        project_id: str,
        board_id: str,
        blocked_key: str,
        blocker_key: str,
        reason: str = "",
    ) -> dict[str, Any]:
        dep_id = f"{board_id}:{blocked_key}:{blocker_key}"
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO task_dependencies("
                "dep_id, project_id, board_id, blocked_key, blocker_key, reason, status, created_at, unblocked_at"
                ") VALUES(?, ?, ?, ?, ?, ?, 'waiting', ?, '')",
                (dep_id, project_id, board_id, blocked_key, blocker_key, redact_value(reason), now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM task_dependencies WHERE dep_id = ?", (dep_id,)
            ).fetchone()
        return dict(row)

    def list_dependencies(
        self,
        *,
        status: str | None = "waiting",
        project_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM task_dependencies {where} ORDER BY created_at ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_dependency_unblocked(self, dep_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE task_dependencies SET status = 'unblocked', unblocked_at = ? WHERE dep_id = ?",
                (_now_iso(), dep_id),
            )
            self._conn.commit()

    def list_active_project_tasks(
        self,
        project_id: str,
        *,
        exclude_task_key: str = "",
        limit: int = 25,
        recent_merged_days: int = 7,
    ) -> list[dict[str, Any]]:
        """Return latest compact summary per active or recently merged task in the project."""
        from datetime import timedelta

        cutoff_merged = (datetime.now(timezone.utc) - timedelta(days=recent_merged_days)).isoformat().replace("+00:00", "Z")
        excl = exclude_task_key.strip().lower()
        active_statuses = {
            "running",
            "published",
            "awaiting_approval",
            "approved",
            "needs_info",
            "failed",
            "budget_exhausted",
            "paused",
            "queued",
        }
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE project_id = ? ORDER BY updated_at DESC LIMIT ?",
                (project_id, max(limit * 5, 100)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for r in rows:
            keys = set(r.keys())
            tk = str(r["task_key"] or "").strip()
            if not tk or tk.lower() == excl or tk in seen:
                continue
            seen.add(tk)
            st = str(r["status"] or "")
            upd = str(r["updated_at"] or "")
            if st not in active_statuses and not (st == "merged" and upd >= cutoff_merged):
                continue
            pr_urls = json.loads(r["pr_urls_json"] or "{}")
            title_val = str(r["task_title"] or "") if "task_title" in keys else ""
            board_st = str(r["board_status"] or "") if "board_status" in keys else ""
            entry: dict[str, Any] = {
                "task_key": tk,
                "title": redact_value(title_val)[:160],
                "status": st,
                "board_status": board_st,
                "updated_at": upd[:20],
            }
            if r["branch"]:
                entry["branch"] = str(r["branch"])
            if pr_urls:
                entry["pr_urls"] = pr_urls
            if r["summary"]:
                entry["summary"] = redact_value(str(r["summary"]))[:200]
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    # -- Watched-chat message buffer (rolling redacted context for resolution detection) --

    @staticmethod
    def _encode_project_ids(project_ids: list[str] | tuple[str, ...] | set[str] | str) -> str:
        if isinstance(project_ids, str):
            raw = [p.strip() for p in project_ids.split(",") if p.strip()]
        else:
            raw = [str(p).strip() for p in project_ids if str(p).strip()]
        uniq = sorted(set(raw))
        return f",{','.join(uniq)}," if uniq else ""

    def _resolve_thread_task_key_unlocked(self, platform: str, chat_id: str, reply_to_message_id: str) -> str:
        cur = reply_to_message_id.strip()
        seen: set[str] = set()
        for _ in range(12):
            if not cur or cur in seen:
                break
            seen.add(cur)
            uid = f"{platform}:{chat_id}:{cur}"
            row = self._conn.execute(
                "SELECT task_key, reply_to_message_id FROM chat_messages WHERE msg_uid = ?",
                (uid,),
            ).fetchone()
            if row is None:
                break
            tk = str(row["task_key"] or "").strip()
            if tk:
                return tk
            cur = str(row["reply_to_message_id"] or "").strip()
        return ""

    def record_chat_message(
        self,
        *,
        platform: str,
        chat_id: str,
        message_id: str,
        text: str,
        author: str = "",
        reply_to_message_id: str = "",
        project_ids: list[str] | tuple[str, ...] | set[str] | str = (),
        task_key: str = "",
        is_resolution_hint: bool = False,
        created_at: str = "",
        retention_days: int = 14,
        prune: bool = True,
    ) -> dict[str, Any]:
        plat = platform.strip() or "telegram"
        cid = str(chat_id).strip()
        mid = str(message_id).strip()
        rep_id = str(reply_to_message_id or "").strip()
        msg_uid = f"{plat}:{cid}:{mid}"
        now_ts = created_at.strip() or _now_iso()
        clean_text = redact_value(text)[:2000]
        clean_author = redact_value(author)[:80]
        proj_blob = self._encode_project_ids(project_ids)
        eff_task_key = task_key.strip()

        with self._lock:
            existing = self._conn.execute(
                "SELECT project_id, task_key FROM chat_messages WHERE msg_uid = ?",
                (msg_uid,),
            ).fetchone()
            if existing is not None:
                old_projs = [p for p in str(existing["project_id"] or "").split(",") if p]
                new_projs = [p for p in proj_blob.split(",") if p]
                proj_blob = self._encode_project_ids(old_projs + new_projs)
                if not eff_task_key:
                    eff_task_key = str(existing["task_key"] or "").strip()
            if not eff_task_key and rep_id:
                eff_task_key = self._resolve_thread_task_key_unlocked(plat, cid, rep_id)

            self._conn.execute(
                "INSERT INTO chat_messages("
                "msg_uid, platform, chat_id, message_id, reply_to_message_id, project_id, task_key, author, text, is_resolution_hint, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(msg_uid) DO UPDATE SET "
                "reply_to_message_id=CASE WHEN excluded.reply_to_message_id != '' THEN excluded.reply_to_message_id ELSE chat_messages.reply_to_message_id END, "
                "project_id=CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE chat_messages.project_id END, "
                "task_key=CASE WHEN excluded.task_key != '' THEN excluded.task_key ELSE chat_messages.task_key END, "
                "author=CASE WHEN excluded.author != '' THEN excluded.author ELSE chat_messages.author END, "
                "text=excluded.text, "
                "is_resolution_hint=MAX(chat_messages.is_resolution_hint, excluded.is_resolution_hint)",
                (
                    msg_uid,
                    plat,
                    cid,
                    mid,
                    rep_id,
                    proj_blob,
                    eff_task_key,
                    clean_author,
                    clean_text,
                    1 if is_resolution_hint else 0,
                    now_ts,
                ),
            )
            if prune and retention_days > 0:
                from datetime import timedelta

                cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat().replace("+00:00", "Z")
                self._conn.execute(
                    "DELETE FROM chat_messages WHERE created_at < ? AND task_key = ''",
                    (cutoff,),
                )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM chat_messages WHERE msg_uid = ?", (msg_uid,)).fetchone()
        return dict(row)

    def get_bound_project_for_task(self, task_key: str) -> str:
        """Return strictly bound project_id for a task created via watched chat or intake, or empty string."""
        tk = str(task_key or "").strip()
        if not tk:
            return ""
        with self._lock:
            row = self._conn.execute(
                "SELECT project_id FROM chat_messages WHERE task_key = ? AND project_id != '' ORDER BY created_at DESC LIMIT 1",
                (tk,),
            ).fetchone()
            if row is not None:
                raw = str(row["project_id"] or "").strip()
                parts = [p.strip() for p in raw.split(",") if p.strip()]
                if len(parts) == 1:
                    return parts[0]
            idea = self._conn.execute(
                "SELECT project_id FROM ideas WHERE ticket_key = ? AND project_id != '' ORDER BY created_at DESC LIMIT 1",
                (tk,),
            ).fetchone()
            if idea is not None:
                pid = str(idea["project_id"] or "").strip()
                if pid:
                    return pid
        return ""

    def link_chat_message_to_task(
        self,
        *,
        platform: str,
        chat_id: str,
        message_id: str,
        project_id: str,
        task_key: str,
    ) -> None:
        plat = platform.strip() or "telegram"
        cid = str(chat_id).strip()
        mid = str(message_id).strip()
        tk = task_key.strip()
        if not cid or not mid or not tk:
            return
        root_uid = f"{plat}:{cid}:{mid}"
        with self._lock:
            row = self._conn.execute(
                "SELECT project_id FROM chat_messages WHERE msg_uid = ?",
                (root_uid,),
            ).fetchone()
            if row is not None:
                projs = [p for p in str(row["project_id"] or "").split(",") if p]
                if project_id.strip():
                    projs.append(project_id.strip())
                proj_blob = self._encode_project_ids(projs)
                self._conn.execute(
                    "UPDATE chat_messages SET task_key = ?, project_id = ? WHERE msg_uid = ?",
                    (tk, proj_blob, root_uid),
                )
            # Propagate task_key to any already-buffered replies in the same thread
            frontier = {mid}
            visited = {mid}
            while frontier:
                placeholders = ",".join("?" for _ in frontier)
                children = self._conn.execute(
                    f"SELECT message_id, project_id FROM chat_messages WHERE platform = ? AND chat_id = ? AND reply_to_message_id IN ({placeholders})",
                    (plat, cid, *sorted(frontier)),
                ).fetchall()
                next_frontier: set[str] = set()
                for ch in children:
                    cmid = str(ch["message_id"])
                    if cmid in visited:
                        continue
                    visited.add(cmid)
                    next_frontier.add(cmid)
                    c_projs = [p for p in str(ch["project_id"] or "").split(",") if p]
                    if project_id.strip():
                        c_projs.append(project_id.strip())
                    self._conn.execute(
                        "UPDATE chat_messages SET task_key = ?, project_id = ? WHERE platform = ? AND chat_id = ? AND message_id = ?",
                        (tk, self._encode_project_ids(c_projs), plat, cid, cmid),
                    )
                frontier = next_frontier
            self._conn.commit()

    def find_chat_thread_task_key(self, *, platform: str, chat_id: str, reply_to_message_id: str) -> str:
        if not reply_to_message_id.strip():
            return ""
        with self._lock:
            return self._resolve_thread_task_key_unlocked(
                platform.strip() or "telegram",
                str(chat_id).strip(),
                str(reply_to_message_id).strip(),
            )

    def list_recent_chat_messages(
        self,
        *,
        platform: str,
        chat_id: str,
        exclude_message_id: str = "",
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Return recent messages from the same chat in chronological order for triage context."""
        plat = platform.strip() or "telegram"
        cid = str(chat_id).strip()
        excl = str(exclude_message_id or "").strip()
        cap = max(0, int(limit))
        if not cid or cap == 0:
            return []
        with self._lock:
            if excl:
                rows = self._conn.execute(
                    "SELECT message_id, reply_to_message_id, author, text, task_key, created_at "
                    "FROM chat_messages WHERE platform = ? AND chat_id = ? AND message_id != ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (plat, cid, excl, cap),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT message_id, reply_to_message_id, author, text, task_key, created_at "
                    "FROM chat_messages WHERE platform = ? AND chat_id = ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (plat, cid, cap),
                ).fetchall()
        return [
            {
                "message_id": str(r["message_id"] or ""),
                "reply_to_message_id": str(r["reply_to_message_id"] or ""),
                "author": str(r["author"] or ""),
                "text": str(r["text"] or ""),
                "task_key": str(r["task_key"] or ""),
                "created_at": str(r["created_at"] or ""),
            }
            for r in reversed(rows)
        ]

    def list_task_chat_context(
        self,
        project_id: str,
        task_key: str,
        *,
        referenced_message_ids: tuple[str, ...] | list[str] = (),
        limit_thread: int = 40,
        limit_hints: int = 15,
        days: int = 14,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return full redacted thread chains (by task_key and referenced message IDs) plus recent resolution hints."""
        from datetime import timedelta

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
        pid = project_id.strip()
        tk = task_key.strip()
        proj_like = f"%,{pid},%"
        thread_replies: list[dict[str, Any]] = []
        recent_hints: list[dict[str, Any]] = []
        seen_uids: set[str] = set()

        def _row_to_item(r: sqlite3.Row, *, include_task_key: bool = False) -> dict[str, Any]:
            item: dict[str, Any] = {
                "chat_id": str(r["chat_id"]),
                "message_id": str(r["message_id"]),
                "author": str(r["author"]),
                "text": str(r["text"]),
                "is_resolution_hint": bool(r["is_resolution_hint"]),
                "created_at": str(r["created_at"])[:20],
            }
            rep = str(r["reply_to_message_id"] or "").strip()
            if rep:
                item["reply_to_message_id"] = rep
            if include_task_key and r["task_key"]:
                item["task_key"] = str(r["task_key"])
            return item

        with self._lock:
            collected_rows: list[sqlite3.Row] = []
            if tk:
                t_rows = self._conn.execute(
                    "SELECT msg_uid, platform, chat_id, message_id, reply_to_message_id, task_key, author, text, is_resolution_hint, created_at "
                    "FROM chat_messages WHERE task_key = ? ORDER BY created_at ASC LIMIT ?",
                    (tk, limit_thread + 1),
                ).fetchall()
                # For tickets created directly from a chat message, the root message text is already in the ticket;
                # keep subsequent thread replies here (referenced_message_ids below always include their full root).
                for idx, r in enumerate(t_rows):
                    uid = str(r["msg_uid"])
                    if uid not in seen_uids:
                        seen_uids.add(uid)
                        if idx == 0 and not str(r["reply_to_message_id"] or "").strip():
                            continue
                        collected_rows.append(r)

            ref_ids = [str(m).strip() for m in referenced_message_ids if str(m).strip()]
            if ref_ids and pid:
                placeholders = ",".join("?" for _ in ref_ids)
                seed_rows = self._conn.execute(
                    "SELECT msg_uid, platform, chat_id, message_id, reply_to_message_id, task_key, author, text, is_resolution_hint, created_at "
                    f"FROM chat_messages WHERE project_id LIKE ? AND message_id IN ({placeholders}) "
                    "ORDER BY created_at ASC",
                    (proj_like, *ref_ids),
                ).fetchall()
                roots_to_expand: set[tuple[str, str, str]] = set()
                for sr in seed_rows:
                    plat = str(sr["platform"])
                    cid = str(sr["chat_id"])
                    cur_row: sqlite3.Row | None = sr
                    visited_up: set[str] = set()
                    root_mid = str(sr["message_id"])
                    # Walk UP reply_to_message_id chain to thread root
                    for _ in range(25):
                        if cur_row is None:
                            break
                        uid = str(cur_row["msg_uid"])
                        if uid not in seen_uids:
                            seen_uids.add(uid)
                            collected_rows.append(cur_row)
                        root_mid = str(cur_row["message_id"])
                        parent_mid = str(cur_row["reply_to_message_id"] or "").strip()
                        if not parent_mid or parent_mid in visited_up:
                            break
                        visited_up.add(parent_mid)
                        cur_row = self._conn.execute(
                            "SELECT msg_uid, platform, chat_id, message_id, reply_to_message_id, task_key, author, text, is_resolution_hint, created_at "
                            "FROM chat_messages WHERE msg_uid = ?",
                            (f"{plat}:{cid}:{parent_mid}",),
                        ).fetchone()
                    roots_to_expand.add((plat, cid, root_mid))
                    roots_to_expand.add((plat, cid, str(sr["message_id"])))

                # Walk DOWN across all replies from discovered roots
                for plat, cid, start_mid in sorted(roots_to_expand):
                    frontier = {start_mid}
                    visited_down = {start_mid}
                    while frontier and len(collected_rows) < limit_thread:
                        ph = ",".join("?" for _ in frontier)
                        children = self._conn.execute(
                            "SELECT msg_uid, platform, chat_id, message_id, reply_to_message_id, task_key, author, text, is_resolution_hint, created_at "
                            f"FROM chat_messages WHERE platform = ? AND chat_id = ? AND reply_to_message_id IN ({ph}) "
                            "ORDER BY created_at ASC",
                            (plat, cid, *sorted(frontier)),
                        ).fetchall()
                        next_frontier: set[str] = set()
                        for ch in children:
                            cmid = str(ch["message_id"])
                            if cmid in visited_down:
                                continue
                            visited_down.add(cmid)
                            next_frontier.add(cmid)
                            uid = str(ch["msg_uid"])
                            if uid not in seen_uids:
                                seen_uids.add(uid)
                                collected_rows.append(ch)
                        frontier = next_frontier

            collected_rows.sort(key=lambda r: (str(r["created_at"]), str(r["message_id"])))
            for r in collected_rows[:limit_thread]:
                thread_replies.append(_row_to_item(r))

            if pid:
                h_rows = self._conn.execute(
                    "SELECT msg_uid, chat_id, message_id, reply_to_message_id, task_key, author, text, is_resolution_hint, created_at "
                    "FROM chat_messages "
                    "WHERE is_resolution_hint = 1 AND created_at >= ? AND project_id LIKE ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (cutoff, proj_like, limit_hints + len(seen_uids)),
                ).fetchall()
                for r in h_rows:
                    if str(r["msg_uid"]) in seen_uids:
                        continue
                    recent_hints.append(_row_to_item(r, include_task_key=True))
                    if len(recent_hints) >= limit_hints:
                        break

        return {
            "thread_replies": thread_replies,
            "recent_resolution_messages": recent_hints,
        }

    # -- Durable outbound tracker outbox (survives tracker outages / 401 / 429) --

    def enqueue_tracker_op(
        self,
        *,
        project_id: str,
        board_id: str,
        task_key: str,
        op_kind: str,
        payload: dict[str, Any],
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        import hashlib

        idem = idempotency_key.strip()
        if idem:
            op_id = f"{board_id}:{op_kind}:{idem}"
        else:
            digest_hex = hashlib.sha256(
                json.dumps(
                    {"b": board_id, "k": task_key, "op": op_kind, "p": payload},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()[:20]
            op_id = f"{board_id}:{task_key}:{op_kind}:{digest_hex}"
        now = _now_iso()
        clean_payload = json.dumps(redact_value(payload), sort_keys=True, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO pending_tracker_ops("
                "op_id, project_id, board_id, task_key, op_kind, payload_json, idempotency_key, "
                "status, attempts, last_error, created_at, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?)",
                (op_id, project_id, board_id, task_key, op_kind, clean_payload, idem, now, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM pending_tracker_ops WHERE op_id = ?", (op_id,)).fetchone()
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        return item

    def list_pending_tracker_ops(
        self,
        *,
        board_id: str | None = None,
        status: str = "pending",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["status = ?"]
        params: list[Any] = [status]
        if board_id:
            clauses.append("board_id = ?")
            params.append(board_id)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM pending_tracker_ops WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at ASC LIMIT ?",
                params,
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item.pop("payload_json"))
            out.append(item)
        return out

    def mark_tracker_op_done(self, op_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE pending_tracker_ops SET status = 'done', last_error = '', updated_at = ? WHERE op_id = ?",
                (_now_iso(), op_id),
            )
            self._conn.commit()

    def mark_tracker_op_retry(self, op_id: str, error: str, *, max_attempts: int = 20) -> None:
        clean_err = redact_value(error)[:300]
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE pending_tracker_ops SET "
                "attempts = attempts + 1, "
                "status = CASE WHEN attempts + 1 >= ? THEN 'dead' ELSE 'pending' END, "
                "last_error = ?, updated_at = ? "
                "WHERE op_id = ?",
                (max_attempts, clean_err, now, op_id),
            )
            self._conn.commit()

    # -- Dialog messages (per-task when task_key != '', per-project when task_key == '') --

    def add_dialog_message(
        self,
        *,
        message_id: str,
        project_id: str,
        task_key: str = "",
        run_id: str = "",
        role: str,
        author: str = "",
        mode: str = "note",
        content: str,
        synced_to_tracker: bool = False,
    ) -> dict[str, Any]:
        raw = str(content or "").strip()
        if not raw:
            raise ValueError("dialog message content cannot be empty")
        if contains_secrets(raw):
            raise ValueError("dialog message rejected due to raw secrets or credentials")
        clean = redact_text(raw)[:4000]
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO dialog_messages("
                "message_id, project_id, task_key, run_id, role, author, mode, content, synced_to_tracker, created_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    project_id,
                    task_key,
                    run_id,
                    role,
                    redact_text(author)[:120],
                    mode,
                    clean,
                    1 if synced_to_tracker else 0,
                    now,
                ),
            )
            self._conn.commit()
        return {
            "message_id": message_id,
            "project_id": project_id,
            "task_key": task_key,
            "run_id": run_id,
            "role": role,
            "author": redact_text(author)[:120],
            "mode": mode,
            "content": clean,
            "synced_to_tracker": bool(synced_to_tracker),
            "created_at": now,
        }

    def list_dialog_messages(
        self,
        project_id: str,
        task_key: str = "",
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dialog_messages WHERE project_id = ? AND task_key = ? "
                "ORDER BY created_at ASC LIMIT ?",
                (project_id, task_key, min(max(1, limit), 200)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["synced_to_tracker"] = bool(item.get("synced_to_tracker"))
            out.append(item)
        return out

    def count_dialog_messages(self, *, project_id: str | None = None) -> dict[tuple[str, str], int]:
        clauses = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT project_id, task_key, COUNT(*) AS cnt FROM dialog_messages {where} "
                "GROUP BY project_id, task_key",
                params,
            ).fetchall()
        return {(str(r["project_id"]), str(r["task_key"])): int(r["cnt"]) for r in rows}

    # -- Interactive dialog sessions (usage metering & attribution) --

    @staticmethod
    def _decode_dialog_session(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            item["cursor"] = json.loads(item.pop("cursor_json") or "{}")
        except ValueError:
            item["cursor"] = {}
        item["cost_usd"] = round(float(item.get("cost_usd") or 0.0), 6)
        item["total_tokens"] = int(item.get("total_tokens") or 0)
        item["input_tokens"] = int(item.get("input_tokens") or 0)
        item["output_tokens"] = int(item.get("output_tokens") or 0)
        return item

    def create_dialog_session(
        self,
        *,
        session_id: str,
        project_id: str,
        task_key: str = "",
        agent_key: str,
        workspace_root: str = "",
        terminal_id: str = "",
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO dialog_sessions("
                "session_id, project_id, task_key, agent_key, workspace_root, terminal_id, "
                "log_path, cursor_json, total_tokens, input_tokens, output_tokens, cost_usd, "
                "last_model, status, started_at, last_synced_at, closed_at"
                ") VALUES(?, ?, ?, ?, ?, ?, '', '{}', 0, 0, 0, 0.0, '', 'active', ?, '', '')",
                (
                    session_id,
                    project_id,
                    task_key,
                    agent_key,
                    workspace_root,
                    terminal_id,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM dialog_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._decode_dialog_session(row)

    def get_dialog_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dialog_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._decode_dialog_session(row) if row is not None else None

    def list_dialog_sessions(
        self,
        *,
        project_id: str | None = None,
        task_key: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if task_key is not None:
            clauses.append("task_key = ?")
            params.append(task_key)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(min(max(1, limit), 500))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dialog_sessions {where} ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._decode_dialog_session(r) for r in rows]

    def update_dialog_session_sync(
        self,
        session_id: str,
        *,
        terminal_id: str | None = None,
        log_path: str | None = None,
        cursor: dict[str, Any] | None = None,
        delta_tokens: int = 0,
        delta_input_tokens: int = 0,
        delta_output_tokens: int = 0,
        delta_cost_usd: float = 0.0,
        last_model: str = "",
        close: bool = False,
    ) -> dict[str, Any] | None:
        now = _now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM dialog_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if existing is None:
                return None
            next_term = terminal_id if terminal_id is not None else str(existing["terminal_id"] or "")
            next_log = log_path if log_path is not None else str(existing["log_path"] or "")
            next_cursor_json = (
                json.dumps(cursor, ensure_ascii=False, sort_keys=True)
                if cursor is not None
                else str(existing["cursor_json"] or "{}")
            )
            next_model = last_model or str(existing["last_model"] or "")
            next_status = "closed" if close else str(existing["status"] or "active")
            next_closed = now if close else str(existing["closed_at"] or "")
            self._conn.execute(
                "UPDATE dialog_sessions SET "
                "terminal_id = ?, log_path = ?, cursor_json = ?, "
                "total_tokens = total_tokens + ?, input_tokens = input_tokens + ?, "
                "output_tokens = output_tokens + ?, cost_usd = cost_usd + ?, "
                "last_model = ?, status = ?, last_synced_at = ?, closed_at = ? "
                "WHERE session_id = ?",
                (
                    next_term,
                    next_log,
                    next_cursor_json,
                    max(0, int(delta_tokens)),
                    max(0, int(delta_input_tokens)),
                    max(0, int(delta_output_tokens)),
                    max(0.0, float(delta_cost_usd)),
                    next_model,
                    next_status,
                    now,
                    next_closed,
                    session_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM dialog_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._decode_dialog_session(row) if row is not None else None

    def sum_dialog_usage_by_task(
        self, *, project_id: str | None = None
    ) -> dict[tuple[str, str], tuple[int, float]]:
        clauses = ["task_key != ''"]
        params: list[Any] = []
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = "WHERE " + " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT project_id, task_key, COALESCE(SUM(total_tokens), 0) AS tok, "
                f"COALESCE(SUM(cost_usd), 0.0) AS cost "
                f"FROM dialog_sessions {where} GROUP BY project_id, task_key",
                params,
            ).fetchall()
        return {
            (str(r["project_id"]), str(r["task_key"])): (int(r["tok"]), float(r["cost"]))
            for r in rows
        }

    # -- Per-task queue controls (priority & hold) and pending board queue snapshot --

    @staticmethod
    def _decode_queue_control(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["priority"] = int(item.get("priority") or 0)
        item["held"] = bool(item.get("held"))
        return item

    def get_task_queue_control(self, board_id: str, task_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_queue_controls WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        return self._decode_queue_control(row) if row is not None else None

    def get_queue_controls_for_board(self, board_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM task_queue_controls WHERE board_id = ?",
                (board_id,),
            ).fetchall()
        return {str(r["task_key"]): self._decode_queue_control(r) for r in rows}

    def list_all_queue_controls(self) -> dict[tuple[str, str], dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM task_queue_controls").fetchall()
        return {(str(r["board_id"]), str(r["task_key"])): self._decode_queue_control(r) for r in rows}

    def upsert_task_queue_control(
        self,
        *,
        board_id: str,
        task_key: str,
        project_id: str = "",
        priority: int | None = None,
        held: bool | None = None,
        reason: str | None = None,
        updated_by: str = "",
    ) -> dict[str, Any]:
        if reason is not None and contains_secrets(reason):
            raise ValueError("queue hold reason rejected due to raw secrets or credentials")
        now = _now_iso()
        with self._lock:
            existing = self.get_task_queue_control(board_id, task_key)
            next_priority = int(existing["priority"]) if existing is not None else 0
            if priority is not None:
                if not (-1000 <= int(priority) <= 1000):
                    raise ValueError("queue priority must be between -1000 and 1000")
                next_priority = int(priority)
            next_held = bool(existing["held"]) if existing is not None else False
            if held is not None:
                next_held = bool(held)
            next_reason = str(existing["reason"]) if existing is not None else ""
            if reason is not None:
                next_reason = redact_text(reason.strip())[:300]
            elif held is False:
                next_reason = ""
            next_proj = project_id or (str(existing["project_id"]) if existing is not None else "")
            self._conn.execute(
                "INSERT INTO task_queue_controls("
                "board_id, task_key, project_id, priority, held, reason, updated_by, updated_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(board_id, task_key) DO UPDATE SET "
                "project_id = CASE WHEN excluded.project_id != '' THEN excluded.project_id ELSE task_queue_controls.project_id END, "
                "priority = excluded.priority, "
                "held = excluded.held, "
                "reason = excluded.reason, "
                "updated_by = excluded.updated_by, "
                "updated_at = excluded.updated_at",
                (
                    board_id,
                    task_key,
                    next_proj,
                    next_priority,
                    1 if next_held else 0,
                    next_reason,
                    redact_text(updated_by)[:120],
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM task_queue_controls WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        return self._decode_queue_control(row)

    def replace_board_queue_items(self, board_id: str, items: list[dict[str, Any]]) -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute("DELETE FROM board_queue_items WHERE board_id = ?", (board_id,))
            for idx, it in enumerate(items):
                tk = str(it.get("task_key") or "").strip()
                if not tk:
                    continue
                self._conn.execute(
                    "INSERT OR REPLACE INTO board_queue_items("
                    "board_id, task_key, title, status, ticket_url, task_type, sprint_id, "
                    "created_at, board_position, synced_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        board_id,
                        tk,
                        self._sanitize_title(str(it.get("title") or "")),
                        str(it.get("status") or ""),
                        self._sanitize_ticket_url(str(it.get("ticket_url") or "")),
                        str(it.get("task_type") or ""),
                        str(it.get("sprint_id") or ""),
                        str(it.get("created_at") or ""),
                        int(it.get("board_position", idx)),
                        now,
                    ),
                )
            self._conn.commit()

    def upsert_board_queue_item(self, board_id: str, item: dict[str, Any]) -> None:
        tk = str(item.get("task_key") or "").strip()
        if not tk:
            return
        now = _now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT board_position FROM board_queue_items WHERE board_id = ? AND task_key = ?",
                (board_id, tk),
            ).fetchone()
            if "board_position" in item and item["board_position"] is not None:
                pos = int(item["board_position"])
            elif existing is not None:
                pos = int(existing["board_position"])
            else:
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(board_position) + 1, 0) AS next_pos FROM board_queue_items WHERE board_id = ?",
                    (board_id,),
                ).fetchone()
                pos = int(max_row["next_pos"]) if max_row is not None else 0
            self._conn.execute(
                "INSERT OR REPLACE INTO board_queue_items("
                "board_id, task_key, title, status, ticket_url, task_type, sprint_id, "
                "created_at, board_position, synced_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    board_id,
                    tk,
                    self._sanitize_title(str(item.get("title") or "")),
                    str(item.get("status") or ""),
                    self._sanitize_ticket_url(str(item.get("ticket_url") or "")),
                    str(item.get("task_type") or ""),
                    str(item.get("sprint_id") or ""),
                    str(item.get("created_at") or now),
                    pos,
                    now,
                ),
            )
            self._conn.commit()

    def list_board_queue_items(self, *, board_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if board_id:
                rows = self._conn.execute(
                    "SELECT * FROM board_queue_items WHERE board_id = ? ORDER BY board_position ASC",
                    (board_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM board_queue_items ORDER BY board_id ASC, board_position ASC"
                ).fetchall()
        return [dict(r) for r in rows]

    def get_board_queue_item(self, board_id: str, task_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM board_queue_items WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        return dict(row) if row is not None else None

    def delete_board_queue_item(self, board_id: str, task_key: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM board_queue_items WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            )
            self._conn.commit()

    @staticmethod
    def _run_status_to_internal_stage(status: str) -> str:
        st = (status or "").strip().lower()
        mapping = {
            "unlabeled": "unlabeled",
            "queued": "unlabeled",
            "approved": "ready",
            "ready": "ready",
            "deferred": "deferred",
            "feature": "deferred",
            "in_progress": "in_progress",
            "running": "in_progress",
            "in_review": "in_review",
            "fixing": "fixing",
            "pr_conflict": "fixing",
            "ready_to_merge": "ready_to_merge",
            "published": "ready_to_merge",
            "awaiting_approval": "ready_to_merge",
            "done": "done",
            "merged": "done",
            "already_done": "done",
            "closed_externally": "done",
            "obsolete": "done",
            "skipped_type": "done",
            "needs_attention": "needs_attention",
            "failed": "needs_attention",
            "blocked": "needs_attention",
            "rejected": "needs_attention",
            "needs_info": "needs_attention",
            "needs_human": "needs_attention",
            "not_reproducible": "needs_attention",
            "budget_exhausted": "needs_attention",
            "paused": "in_progress",
        }
        return mapping.get(st, "needs_attention")

    @staticmethod
    def _hydrate_internal_task_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            labels = json.loads(d.get("labels_json") or "[]")
            d["labels"] = [str(x) for x in labels if str(x).strip()] if isinstance(labels, list) else []
        except json.JSONDecodeError:
            d["labels"] = []
        return d

    def sync_external_task(
        self,
        board_id: str,
        task_key: str,
        *,
        project_id: str = "",
        title: str = "",
        description: str = "",
        ticket_url: str = "",
        task_type: str = "Bug",
        labels: tuple[str, ...] | list[str] = (),
        sprint_id: str = "",
        team: str = "",
        assignee: str = "",
        board_status: str = "",
        external_version: int = 1,
        created_at: str = "",
        closed_external: bool = False,
    ) -> dict[str, Any]:
        """Upsert an external task into internal_tasks without resetting already-triaged internal stages."""
        now = _now_iso()
        clean_title = self._sanitize_title(title)
        clean_url = self._sanitize_ticket_url(ticket_url)
        clean_desc = ""
        if description and not contains_secrets(description):
            clean_desc = redact_text(description)[:10000]
        labels_json = json.dumps([str(x).strip() for x in labels if str(x).strip()], ensure_ascii=False)
        is_closed = closed_external or (board_status or "").strip().lower() in TERMINAL_BOARD_STATUSES

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
            if existing is not None:
                ex = dict(existing)
                eff_pid = str(ex.get("project_id") or "") or project_id
                rework_row = self._conn.execute(
                    "SELECT 1 FROM runtime_flags WHERE flag_key = ?",
                    (f"rework_after_merge:{board_id}:{task_key}",),
                ).fetchone()
                eff_stage = "done" if (is_closed and rework_row is None) else str(ex.get("stage") or "unlabeled")
                eff_title = clean_title or str(ex.get("title") or "")
                eff_desc = clean_desc or str(ex.get("description") or "")
                eff_url = clean_url or str(ex.get("ticket_url") or "")
                eff_type = task_type or str(ex.get("task_type") or "Bug")
                eff_labels = labels_json if labels else str(ex.get("labels_json") or "[]")
                eff_sprint = sprint_id if sprint_id else str(ex.get("sprint_id") or "")
                eff_team = team if team else str(ex.get("team") or "")
                eff_assignee = assignee if assignee else str(ex.get("assignee") or "")
                eff_bstatus = board_status if board_status else str(ex.get("board_status") or "")
                eff_ver = max(int(ex.get("external_version") or 1), int(external_version or 1))
                eff_created = str(ex.get("created_at") or "") or created_at or now
                eff_updated = now if eff_stage != ex.get("stage") else str(ex.get("updated_at") or now)
                self._conn.execute(
                    "UPDATE internal_tasks SET project_id=?, stage=?, title=?, description=?, ticket_url=?, "
                    "task_type=?, labels_json=?, sprint_id=?, team=?, assignee=?, board_status=?, "
                    "external_version=?, created_at=?, updated_at=?, synced_at=? "
                    "WHERE board_id=? AND task_key=?",
                    (
                        eff_pid, eff_stage, eff_title, eff_desc, eff_url,
                        eff_type, eff_labels, eff_sprint, eff_team, eff_assignee, eff_bstatus,
                        eff_ver, eff_created, eff_updated, now,
                        board_id, task_key,
                    ),
                )
            else:
                # Seed initial stage from latest historical run when migrating existing DBs so processed tasks are not re-run.
                hist = self._conn.execute(
                    "SELECT project_id, status, work_type FROM runs WHERE board_id = ? AND task_key = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (board_id, task_key),
                ).fetchone()
                if is_closed:
                    init_stage = "done"
                    init_pid = project_id or (str(hist["project_id"]) if hist else "")
                    init_wtype = str(hist["work_type"]) if hist else "bug"
                elif hist is not None:
                    init_stage = self._run_status_to_internal_stage(str(hist["status"] or ""))
                    init_pid = project_id or str(hist["project_id"] or "")
                    init_wtype = str(hist["work_type"] or "bug")
                else:
                    init_stage = "unlabeled"
                    init_pid = project_id
                    tt_low = (task_type or "").strip().lower()
                    if tt_low in ("feature", "story"):
                        init_wtype = "feature"
                    elif tt_low in ("task", "chore"):
                        init_wtype = "chore"
                    elif tt_low == "research":
                        init_wtype = "research"
                    elif tt_low == "manual":
                        init_wtype = "manual"
                    else:
                        init_wtype = "bug"
                self._conn.execute(
                    "INSERT INTO internal_tasks("
                    "board_id, task_key, project_id, stage, title, description, ticket_url, task_type, work_type, "
                    "labels_json, sprint_id, team, assignee, board_status, external_version, created_at, updated_at, synced_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        board_id, task_key, init_pid, init_stage, clean_title, clean_desc, clean_url,
                        task_type or "Bug", init_wtype, labels_json, sprint_id, team, assignee,
                        board_status, int(external_version or 1), created_at or now, now, now,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        assert row is not None
        return self._hydrate_internal_task_row(row)

    def set_internal_task_stage(
        self,
        board_id: str,
        task_key: str,
        stage: str,
        *,
        project_id: str = "",
        title: str | None = None,
        description: str | None = None,
        work_type: str | None = None,
        board_status: str | None = None,
    ) -> dict[str, Any] | None:
        now = _now_iso()
        clean_desc = ""
        if description is not None and description.strip() and not contains_secrets(description):
            clean_desc = redact_text(description)[:10000]
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO internal_tasks("
                    "board_id, task_key, project_id, stage, title, description, work_type, board_status, created_at, updated_at, synced_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        board_id,
                        task_key,
                        project_id,
                        stage,
                        self._sanitize_title(title or ""),
                        clean_desc,
                        work_type or "bug",
                        board_status or "",
                        now,
                        now,
                        now,
                    ),
                )
            else:
                ex = dict(existing)
                eff_pid = project_id or str(ex.get("project_id") or "")
                eff_title = self._sanitize_title(title) if title is not None and title.strip() else str(ex.get("title") or "")
                eff_desc = clean_desc or str(ex.get("description") or "")
                eff_wt = work_type if work_type else str(ex.get("work_type") or "bug")
                eff_bs = board_status if board_status is not None else str(ex.get("board_status") or "")
                self._conn.execute(
                    "UPDATE internal_tasks SET project_id=?, stage=?, title=?, description=?, work_type=?, board_status=?, updated_at=? "
                    "WHERE board_id=? AND task_key=?",
                    (eff_pid, stage, eff_title, eff_desc, eff_wt, eff_bs, now, board_id, task_key),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        return self._hydrate_internal_task_row(row) if row is not None else None

    def get_internal_task(self, board_id: str, task_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (board_id, task_key),
            ).fetchone()
        return self._hydrate_internal_task_row(row) if row is not None else None

    def find_internal_task_by_key(self, task_key: str, *, project_id: str = "") -> dict[str, Any] | None:
        with self._lock:
            if project_id:
                row = self._conn.execute(
                    "SELECT * FROM internal_tasks WHERE task_key = ? AND (project_id = ? OR project_id = '') "
                    "ORDER BY CASE WHEN project_id = ? THEN 0 ELSE 1 END, updated_at DESC LIMIT 1",
                    (task_key, project_id, project_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM internal_tasks WHERE task_key = ? ORDER BY updated_at DESC LIMIT 1",
                    (task_key,),
                ).fetchone()
        return self._hydrate_internal_task_row(row) if row is not None else None

    def list_internal_tasks(
        self,
        *,
        board_id: str | None = None,
        project_id: str | None = None,
        stages: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if board_id:
            clauses.append("board_id = ?")
            params.append(board_id)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        if stages:
            placeholders = ",".join("?" for _ in stages)
            clauses.append(f"stage IN ({placeholders})")
            params.extend(stages)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM internal_tasks {where} ORDER BY created_at DESC, updated_at DESC",
                params,
            ).fetchall()
        return [self._hydrate_internal_task_row(r) for r in rows]

    def create_local_task(
        self,
        project_id: str,
        *,
        title: str,
        description: str,
        task_type: str = "Bug",
        labels: tuple[str, ...] = (),
        board_id: str = "",
        stage: str = "unlabeled",
    ) -> dict[str, Any]:
        """Create a board-less task directly inside internal_tasks (e.g. for local/GitHub-only projects)."""
        if contains_secrets(title) or contains_secrets(description):
            raise ValueError("raw secrets are forbidden in local tasks")
        bid = board_id or f"local-{project_id}"
        clean_title = self._sanitize_title(title) or "Новая задача"
        clean_desc = redact_text((description or "").strip())[:10000]
        labels_json = json.dumps([str(x).strip() for x in labels if str(x).strip()], ensure_ascii=False)
        now = _now_iso()
        seq_key = f"local_task_seq:{project_id}"
        with self._lock:
            seq_row = self._conn.execute(
                "SELECT flag_value FROM runtime_flags WHERE flag_key = ?",
                (seq_key,),
            ).fetchone()
            next_seq = (int(seq_row["flag_value"]) + 1) if seq_row is not None else 1
            self._conn.execute(
                "INSERT INTO runtime_flags(flag_key, flag_value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(flag_key) DO UPDATE SET flag_value=excluded.flag_value, updated_at=excluded.updated_at",
                (seq_key, str(next_seq), now),
            )
            task_key = f"LOCAL-{next_seq}"
            work_type = "feature" if task_type.lower() == "feature" else "bug"
            self._conn.execute(
                "INSERT INTO internal_tasks("
                "board_id, task_key, project_id, stage, title, description, ticket_url, task_type, work_type, "
                "labels_json, sprint_id, team, assignee, board_status, external_version, created_at, updated_at, synced_at"
                ") VALUES(?, ?, ?, ?, ?, ?, '', ?, ?, ?, '', '', 'me', 'TODO', 1, ?, ?, ?)",
                (
                    bid, task_key, project_id, stage, clean_title, clean_desc,
                    task_type or "Bug", work_type, labels_json, now, now, now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM internal_tasks WHERE board_id = ? AND task_key = ?",
                (bid, task_key),
            ).fetchone()
        assert row is not None
        return self._hydrate_internal_task_row(row)

    def create_web_session(
        self,
        *,
        token_hash: str,
        user_id: str,
        actor: str,
        scope: str,
        now_ts: float,
        expires_at: float,
    ) -> dict[str, Any]:
        """Persist a hashed web session token and prune expired/old-revoked rows."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM web_sessions WHERE expires_at <= ? OR (revoked_at IS NOT NULL AND revoked_at <= ?)",
                (float(now_ts), float(now_ts) - 86400.0),
            )
            self._conn.execute(
                "INSERT INTO web_sessions("
                "token_hash, user_id, actor, scope, created_at, last_seen_at, expires_at, revoked_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    str(token_hash),
                    str(user_id),
                    str(actor),
                    str(scope),
                    float(now_ts),
                    float(now_ts),
                    float(expires_at),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM web_sessions WHERE token_hash = ?",
                (str(token_hash),),
            ).fetchone()
        return dict(row) if row is not None else {}

    def get_active_web_session(self, token_hash: str, *, now_ts: float) -> dict[str, Any] | None:
        """Return active (unrevoked, unexpired) web session row by SHA-256 token hash."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM web_sessions WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > ?",
                (str(token_hash), float(now_ts)),
            ).fetchone()
        return dict(row) if row is not None else None

    def touch_web_session(
        self,
        token_hash: str,
        *,
        now_ts: float,
        expires_at: float,
        min_interval_seconds: float = 300.0,
    ) -> bool:
        """Extend sliding expiry when enough time elapsed since last_seen_at; return True if updated."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE web_sessions SET last_seen_at = ?, expires_at = ? "
                "WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > ? AND (? - last_seen_at) >= ?",
                (
                    float(now_ts),
                    float(expires_at),
                    str(token_hash),
                    float(now_ts),
                    float(now_ts),
                    float(min_interval_seconds),
                ),
            )
            updated = cur.rowcount > 0
            if updated:
                self._conn.commit()
        return updated

    def revoke_web_session(self, token_hash: str, *, now_ts: float) -> int:
        """Mark a single persistent web session revoked."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE web_sessions SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                (float(now_ts), str(token_hash)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def revoke_web_sessions(self, *, user_id: str | None = None, now_ts: float) -> int:
        """Revoke all active web sessions, or only those belonging to user_id."""
        with self._lock:
            if user_id:
                cur = self._conn.execute(
                    "UPDATE web_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                    (float(now_ts), str(user_id).strip()),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE web_sessions SET revoked_at = ? WHERE revoked_at IS NULL",
                    (float(now_ts),),
                )
            self._conn.commit()
            return int(cur.rowcount)

    @staticmethod
    def _decode_live_session(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            raw_bases = json.loads(item.pop("base_commits_json", "{}") or "{}")
            item["base_commits"] = (
                {str(k): str(v) for k, v in raw_bases.items()} if isinstance(raw_bases, dict) else {}
            )
        except ValueError:
            item["base_commits"] = {}
        item["interactive_supported"] = bool(item.get("interactive_supported"))
        item["is_backlog"] = bool(item.get("is_backlog"))
        item["task_version"] = int(item.get("task_version") or 0)
        item["attempt"] = int(item.get("attempt") or 1)
        return item

    def upsert_live_session(
        self,
        *,
        run_id: str,
        project_id: str,
        task_key: str,
        status: str,
        board_id: str = "",
        task_version: int = 0,
        work_type: str = "bug",
        complexity: str = "low",
        provider: str = "",
        tier_name: str = "",
        model: str = "",
        effort: str = "",
        stage: str = "edit",
        attempt: int = 1,
        conversation_id: str = "",
        interactive_supported: bool = False,
        resume_mode: str = "",
        resume_prompt: str = "",
        session_dir: str = "",
        base_commits: dict[str, str] | None = None,
        is_backlog: bool = False,
        last_error: str = "",
    ) -> dict[str, Any]:
        """Insert or update a per-run live executor session record."""
        now = _now_iso()
        clean_err = redact_text(last_error)[:500] if last_error else ""
        clean_prompt = redact_text(resume_prompt)[:4000] if resume_prompt else ""
        bases_json = json.dumps(
            {str(k): str(v) for k, v in sorted((base_commits or {}).items())},
            sort_keys=True,
        )
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM live_sessions WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO live_sessions("
                    "run_id, project_id, board_id, task_key, task_version, work_type, complexity, "
                    "provider, tier_name, model, effort, stage, attempt, conversation_id, status, "
                    "interactive_supported, resume_mode, resume_prompt, session_dir, base_commits_json, "
                    "is_backlog, last_error, created_at, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        project_id,
                        board_id,
                        task_key,
                        int(task_version),
                        work_type,
                        complexity,
                        provider,
                        tier_name,
                        model,
                        effort,
                        stage,
                        int(attempt),
                        conversation_id,
                        status,
                        1 if interactive_supported else 0,
                        resume_mode,
                        clean_prompt,
                        session_dir,
                        bases_json,
                        1 if is_backlog else 0,
                        clean_err,
                        now,
                        now,
                    ),
                )
            else:
                prev = dict(existing)
                self._conn.execute(
                    "UPDATE live_sessions SET "
                    "board_id=?, task_version=?, work_type=?, complexity=?, "
                    "provider=?, tier_name=?, model=?, effort=?, stage=?, attempt=?, "
                    "conversation_id=?, status=?, interactive_supported=?, "
                    "resume_mode=?, resume_prompt=?, session_dir=?, base_commits_json=?, "
                    "is_backlog=?, last_error=?, updated_at=? "
                    "WHERE run_id=?",
                    (
                        board_id or str(prev.get("board_id") or ""),
                        int(task_version) if task_version else int(prev.get("task_version") or 0),
                        work_type or str(prev.get("work_type") or "bug"),
                        complexity or str(prev.get("complexity") or "low"),
                        provider or str(prev.get("provider") or ""),
                        tier_name or str(prev.get("tier_name") or ""),
                        model or str(prev.get("model") or ""),
                        effort or str(prev.get("effort") or ""),
                        stage or str(prev.get("stage") or "edit"),
                        int(attempt) if attempt else int(prev.get("attempt") or 1),
                        conversation_id or str(prev.get("conversation_id") or ""),
                        status,
                        1 if interactive_supported else int(prev.get("interactive_supported") or 0),
                        resume_mode if resume_mode != "" else str(prev.get("resume_mode") or ""),
                        clean_prompt if resume_prompt != "" else str(prev.get("resume_prompt") or ""),
                        session_dir or str(prev.get("session_dir") or ""),
                        bases_json if base_commits is not None else str(prev.get("base_commits_json") or "{}"),
                        1 if is_backlog else int(prev.get("is_backlog") or 0),
                        clean_err,
                        now,
                        run_id,
                    ),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM live_sessions WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        assert row is not None
        return self._decode_live_session(row)

    def get_live_session(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM live_sessions WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return self._decode_live_session(row) if row is not None else None

    def get_latest_live_session_for_task(self, project_id: str, task_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM live_sessions WHERE project_id = ? AND task_key = ? "
                "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (project_id, task_key),
            ).fetchone()
        return self._decode_live_session(row) if row is not None else None

    def list_live_sessions(
        self,
        *,
        status: str | tuple[str, ...] | None = None,
        project_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            if isinstance(status, str):
                clauses.append("status = ?")
                params.append(status)
            else:
                st_list = [str(s) for s in status if str(s)]
                if st_list:
                    placeholders = ", ".join("?" for _ in st_list)
                    clauses.append(f"status IN ({placeholders})")
                    params.extend(st_list)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM live_sessions{where} ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._decode_live_session(r) for r in rows]

    def transition_live_session_status(
        self,
        run_id: str,
        *,
        expected_statuses: tuple[str, ...],
        new_status: str,
        conversation_id: str | None = None,
        resume_mode: str | None = None,
        resume_prompt: str | None = None,
        last_error: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically transition live_sessions.status when current status matches expected_statuses."""
        if not expected_statuses:
            return None
        now = _now_iso()
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [new_status, now]
        if conversation_id is not None:
            sets.append("conversation_id = ?")
            params.append(str(conversation_id))
        if resume_mode is not None:
            sets.append("resume_mode = ?")
            params.append(str(resume_mode))
        if resume_prompt is not None:
            sets.append("resume_prompt = ?")
            params.append(redact_text(resume_prompt)[:4000] if resume_prompt else "")
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(redact_text(last_error)[:500] if last_error else "")
        placeholders = ", ".join("?" for _ in expected_statuses)
        params.append(run_id)
        params.extend(expected_statuses)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE live_sessions SET {', '.join(sets)} WHERE run_id = ? AND status IN ({placeholders})",
                tuple(params),
            )
            if cur.rowcount <= 0:
                return None
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM live_sessions WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return self._decode_live_session(row) if row is not None else None

    def has_active_live_session(self, project_id: str, task_key: str) -> bool:
        """Return True when the task has an active or paused live worker session."""
        placeholders = ", ".join("?" for _ in ACTIVE_LIVE_SESSION_STATUSES)
        with self._lock:
            row = self._conn.execute(
                f"SELECT 1 FROM live_sessions WHERE project_id = ? AND task_key = ? "
                f"AND status IN ({placeholders}) LIMIT 1",
                (project_id, task_key, *sorted(ACTIVE_LIVE_SESSION_STATUSES)),
            ).fetchone()
        return row is not None

    def _decode_task_context(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["base_commits"] = json.loads(d.pop("base_commits_json", "{}") or "{}")
        except json.JSONDecodeError:
            d["base_commits"] = {}
        d["worker_turns"] = int(d.get("worker_turns") or 0)
        d["reviewer_turns"] = int(d.get("reviewer_turns") or 0)
        return d

    def get_task_context(self, project_id: str, task_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM task_context WHERE project_id = ? AND task_key = ?",
                (project_id, task_key),
            ).fetchone()
        return self._decode_task_context(row) if row is not None else None

    def upsert_task_context(
        self,
        project_id: str,
        task_key: str,
        *,
        task_dir: str | None = None,
        base_commits: dict[str, str] | None = None,
        worker_conversation_id: str | None = None,
        worker_provider: str | None = None,
        worker_model: str | None = None,
        worker_turns: int | None = None,
        reviewer_conversation_id: str | None = None,
        reviewer_provider: str | None = None,
        reviewer_model: str | None = None,
        reviewer_turns: int | None = None,
        handoff_summary: str | None = None,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self._lock:
            existing_row = self._conn.execute(
                "SELECT * FROM task_context WHERE project_id = ? AND task_key = ?",
                (project_id, task_key),
            ).fetchone()
            existing = self._decode_task_context(existing_row) if existing_row is not None else {}
            merged_dir = task_dir if task_dir is not None else str(existing.get("task_dir") or "")
            merged_bases = base_commits if base_commits is not None else dict(existing.get("base_commits") or {})
            w_cid = worker_conversation_id if worker_conversation_id is not None else str(existing.get("worker_conversation_id") or "")
            w_prov = worker_provider if worker_provider is not None else str(existing.get("worker_provider") or "")
            w_mod = worker_model if worker_model is not None else str(existing.get("worker_model") or "")
            w_turns = int(worker_turns) if worker_turns is not None else int(existing.get("worker_turns") or 0)
            r_cid = reviewer_conversation_id if reviewer_conversation_id is not None else str(existing.get("reviewer_conversation_id") or "")
            r_prov = reviewer_provider if reviewer_provider is not None else str(existing.get("reviewer_provider") or "")
            r_mod = reviewer_model if reviewer_model is not None else str(existing.get("reviewer_model") or "")
            r_turns = int(reviewer_turns) if reviewer_turns is not None else int(existing.get("reviewer_turns") or 0)
            handoff = (handoff_summary if handoff_summary is not None else str(existing.get("handoff_summary") or ""))[:4000]
            self._conn.execute(
                """
                INSERT INTO task_context(
                    project_id, task_key, task_dir, base_commits_json,
                    worker_conversation_id, worker_provider, worker_model, worker_turns,
                    reviewer_conversation_id, reviewer_provider, reviewer_model, reviewer_turns,
                    handoff_summary, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, task_key) DO UPDATE SET
                    task_dir=excluded.task_dir,
                    base_commits_json=excluded.base_commits_json,
                    worker_conversation_id=excluded.worker_conversation_id,
                    worker_provider=excluded.worker_provider,
                    worker_model=excluded.worker_model,
                    worker_turns=excluded.worker_turns,
                    reviewer_conversation_id=excluded.reviewer_conversation_id,
                    reviewer_provider=excluded.reviewer_provider,
                    reviewer_model=excluded.reviewer_model,
                    reviewer_turns=excluded.reviewer_turns,
                    handoff_summary=excluded.handoff_summary,
                    updated_at=excluded.updated_at
                """,
                (
                    project_id,
                    task_key,
                    merged_dir,
                    json.dumps(merged_bases, sort_keys=True),
                    w_cid,
                    w_prov,
                    w_mod,
                    w_turns,
                    r_cid,
                    r_prov,
                    r_mod,
                    r_turns,
                    handoff,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM task_context WHERE project_id = ? AND task_key = ?",
                (project_id, task_key),
            ).fetchone()
        return self._decode_task_context(row)

    def delete_task_context(self, project_id: str, task_key: str) -> str:
        """Delete task_context row and return its stored task_dir (if any) for disk cleanup."""
        with self._lock:
            row = self._conn.execute(
                "SELECT task_dir FROM task_context WHERE project_id = ? AND task_key = ?",
                (project_id, task_key),
            ).fetchone()
            task_dir = str(row["task_dir"] or "") if row is not None else ""
            self._conn.execute(
                "DELETE FROM task_context WHERE project_id = ? AND task_key = ?",
                (project_id, task_key),
            )
            self._conn.commit()
        return task_dir

    def list_task_contexts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM task_context ORDER BY updated_at ASC").fetchall()
        return [self._decode_task_context(r) for r in rows]
