"""Zero-dependency SQLite WAL state store for events, runs, budgets, monitors, and control API."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from ..core.security import redact_value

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
    tokens_used INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    is_backlog INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_project_status ON runs(project_id, status);

CREATE TABLE IF NOT EXISTS budget_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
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
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class StateStore:
    """Thread-safe SQLite WAL store backing journal, budgets, monitors, and Control API."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "is_backlog" not in cols:
                self._conn.execute("ALTER TABLE runs ADD COLUMN is_backlog INTEGER NOT NULL DEFAULT 0")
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
        tokens_used: int = 0,
        cost_usd: float = 0.0,
        is_backlog: bool | None = None,
    ) -> None:
        bl_val = 1 if is_backlog else 0
        bl_set = 1 if is_backlog is not None else 0
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs(run_id, project_id, board_id, task_key, task_version, work_type, complexity, "
                "status, branch, repos_json, pr_urls_json, diff_text, summary, tokens_used, cost_usd, is_backlog, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET "
                "work_type=excluded.work_type, complexity=excluded.complexity, status=excluded.status, "
                "branch=CASE WHEN excluded.branch != '' THEN excluded.branch ELSE runs.branch END, "
                "repos_json=CASE WHEN excluded.repos_json != '{}' THEN excluded.repos_json ELSE runs.repos_json END, "
                "pr_urls_json=CASE WHEN excluded.pr_urls_json != '{}' THEN excluded.pr_urls_json ELSE runs.pr_urls_json END, "
                "diff_text=CASE WHEN excluded.diff_text != '' THEN excluded.diff_text ELSE runs.diff_text END, "
                "summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE runs.summary END, "
                "tokens_used=MAX(runs.tokens_used, excluded.tokens_used), "
                "cost_usd=MAX(runs.cost_usd, excluded.cost_usd), "
                "is_backlog=CASE WHEN ? = 1 THEN excluded.is_backlog ELSE runs.is_backlog END, "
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
                    tokens_used,
                    cost_usd,
                    bl_val,
                    _now_iso(),
                    bl_set,
                ),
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

    @staticmethod
    def _decode_run(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["repos"] = json.loads(item.pop("repos_json"))
        item["pr_urls"] = json.loads(item.pop("pr_urls_json"))
        return item

    # -- Budgets --

    def add_budget_usage(self, day: str, project_id: str, run_id: str, tokens: int, cost_usd: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO budget_usage(day, project_id, run_id, tokens, cost_usd, recorded_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (day, project_id, run_id, tokens, cost_usd, _now_iso()),
            )
            self._conn.commit()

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

    def get_daily_backlog_usage(self, day: str, project_id: str) -> tuple[int, float]:
        """Return (count_of_backlog_runs_today, sum_of_cost_usd) for a project."""
        prefix = f"{day}%"
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(cost_usd), 0.0) FROM runs "
                "WHERE project_id = ? AND is_backlog = 1 AND updated_at LIKE ? AND status != 'skipped_type'",
                (project_id, prefix),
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
    ) -> int:
        with self._lock:
            if status:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM monitor_fingerprints WHERE project_id = ? AND first_seen >= ? AND status = ?",
                    (project_id, since_iso, status),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM monitor_fingerprints WHERE project_id = ? AND first_seen >= ?",
                    (project_id, since_iso),
                ).fetchone()
            return int(row[0])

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
