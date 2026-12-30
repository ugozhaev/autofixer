"""Configurable MCP-over-HTTP Vibe tracker adapter (endpoint & credentials supplied externally)."""
import hashlib
import json
import os
from pathlib import Path
import re
import time
import tomllib
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid

from ..core.models import SprintInfo, Task, TrackerConfig
from .base import ConflictError, TrackerCapabilities, TrackerError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_VIBE_IDEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_VIBE_IDEM_INVALID_RE = re.compile(r"[^A-Za-z0-9._:-]+")


def normalize_vibe_idempotency_key(raw: str) -> str:
    """Normalize any idempotency key to Vibe's strict schema (8..128 chars, ^[A-Za-z0-9][A-Za-z0-9._:-]+$)."""
    text = (raw or "").strip()
    if _VIBE_IDEM_RE.fullmatch(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24] if text else uuid.uuid4().hex[:24]
    prefix = _VIBE_IDEM_INVALID_RE.sub("-", text).lstrip("._:-")[:64].rstrip("-")
    return f"{prefix}-{digest}" if prefix else f"af-{digest}"


def resolve_vibe_authorization(config: TrackerConfig, *, home: Path | None = None) -> str:
    """Resolve Authorization header strictly for the configured endpoint (no hardcoded URLs)."""
    if config.token_env:
        token = os.environ.get(config.token_env, "").strip()
        if token:
            return token if token.lower().startswith("bearer ") else f"Bearer {token}"

    token_file_env = os.environ.get("AUTOFIXER_VIBE_TOKEN_FILE", "").strip()
    if token_file_env:
        p = Path(token_file_env).expanduser()
        if p.is_symlink() or not p.is_file() or p.stat().st_mode & 0o077:
            raise TrackerError("vibe token file must be a regular file with mode 0600")
        val = p.read_text(encoding="utf-8").strip()
        if val:
            return val if val.lower().startswith("bearer ") else f"Bearer {val}"

    # Optional fallback: read matching MCP server entry from local Codex config by exact endpoint URL.
    codex_cfg = (home or Path.home()) / ".codex/config.toml"
    if config.endpoint and codex_cfg.is_file() and not codex_cfg.is_symlink():
        parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        for server in (parsed.get("mcp_servers") or {}).values():
            if not isinstance(server, dict):
                continue
            if str(server.get("url", "")).rstrip("/") == config.endpoint.rstrip("/"):
                auth = (server.get("http_headers") or {}).get("Authorization")
                if isinstance(auth, str) and auth.strip():
                    return auth.strip()

    raise TrackerError("missing vibe auth token (configure tracker.token_env, AUTOFIXER_VIBE_TOKEN_FILE, or matching MCP server)")


class VibeTracker:
    """Adapter for Vibe MCP-over-HTTP boards with handshake, SSE parsing, and optimistic locking."""

    def __init__(
        self,
        config: TrackerConfig,
        *,
        transport: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        home: Path | None = None,
        use_active_sprint: bool = False,
        discover_columns: bool | None = None,
    ):
        self.config = config
        self.use_active_sprint = use_active_sprint
        self._discover_columns = (transport is None) if discover_columns is None else bool(discover_columns)
        self.capabilities = TrackerCapabilities(
            optimistic_locking=True,
            idempotency_keys=True,
            supports_create=True,
            supports_sprints=True,
        )
        self._transport = transport
        self._home = home
        self._http: urllib.request.OpenerDirector | None = None
        self._headers: dict[str, str] = {}
        self._initialized = False
        self._default_team: str | None = None
        self._project_columns_loaded: bool = False
        self._columns_by_team: dict[str, set[str]] = {}
        self._done_column_by_team: dict[str, str] = {}
        self._todo_column_by_team: dict[str, str] = {}
        self._all_columns: set[str] = set()
        self._project_labels: tuple[str, ...] | None = None

    def _ensure_session(self) -> None:
        if self._initialized:
            return
        if not self.config.endpoint:
            raise TrackerError("vibe tracker.endpoint must be configured in external profile")
        auth = resolve_vibe_authorization(self.config, home=self._home)
        self._http = urllib.request.build_opener(_NoRedirect())
        self._headers = {
            "Authorization": auth,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        hello = None
        for attempt in range(2):
            try:
                hello = self._rpc(
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "autofixer", "version": "0.1.0"},
                    },
                )
                break
            except TrackerError:
                if attempt == 1:
                    raise
                time.sleep(1)
        if isinstance(hello, dict) and hello.get("protocolVersion"):
            self._headers["MCP-Protocol-Version"] = str(hello["protocolVersion"])
        self._rpc("notifications/initialized", {}, notification=True)
        self._initialized = True

    def _rpc(self, method: str, params: dict[str, Any], *, notification: bool = False) -> Any:
        assert self._http is not None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            msg["id"] = str(uuid.uuid4())
        req = urllib.request.Request(
            self.config.endpoint,
            data=json.dumps(msg).encode("utf-8"),
            method="POST",
            headers=self._headers,
        )
        try:
            with self._http.open(req, timeout=20) as resp:
                session = resp.headers.get("Mcp-Session-Id")
                if session:
                    self._headers["Mcp-Session-Id"] = session
                if notification:
                    return None
                if resp.headers.get_content_type() == "text/event-stream":
                    data = None
                    for raw_line in resp:
                        if raw_line.startswith(b"data:"):
                            candidate = json.loads(raw_line[5:].decode("utf-8"))
                            if candidate.get("id") == msg["id"]:
                                data = candidate
                                break
                    if data is None:
                        raise TrackerError("incomplete vibe SSE stream")
                else:
                    data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise ConflictError("vibe version conflict") from exc
            raise TrackerError(f"vibe HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise TrackerError(f"vibe request failed: {exc}") from exc

        if not isinstance(data, dict) or data.get("id") != msg["id"] or "result" not in data:
            raise TrackerError("vibe MCP rejected request")
        return data["result"]

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport(tool, arguments)
        self._ensure_session()
        params = {"name": tool, "arguments": arguments}
        try:
            res = self._rpc("tools/call", params)
        except TrackerError as exc:
            self._initialized = False
            msg = str(exc)
            if any(code in msg for code in ("HTTP 401", "HTTP 403", "HTTP 429")):
                raise
            session_expired = any(code in msg for code in ("HTTP 400", "HTTP 404", "HTTP 410"))
            if tool not in ("list_tasks", "get_task") and not session_expired:
                raise
            time.sleep(1)
            self._ensure_session()
            res = self._rpc("tools/call", params)

        if not isinstance(res, dict):
            raise TrackerError("unexpected vibe tool envelope")
        structured = res.get("structuredContent")
        if structured is None:
            content = res.get("content") or []
            if content and isinstance(content[0], dict) and content[0].get("text"):
                structured = json.loads(content[0]["text"])
            else:
                structured = {}
        if res.get("isError") or (isinstance(structured, dict) and "error" in structured):
            err = structured.get("error", {}) if isinstance(structured, dict) else {}
            code = str(err.get("code", "")).upper() if isinstance(err, dict) else ""
            if code in ("STALE_CONTEXT", "VERSION_CONFLICT", "CONFLICT") or "CONFLICT" in str(res).upper():
                raise ConflictError("vibe conflict")
            raise TrackerError(f"vibe tool error: {code or 'unknown'}")
        return structured if isinstance(structured, dict) else {}

    def _to_task(self, item: dict[str, Any]) -> Task:
        desc = item.get("description", "")
        if isinstance(desc, dict):
            desc = str(desc.get("value", ""))
        labels = tuple(
            lbl["name"] if isinstance(lbl, dict) else str(lbl)
            for lbl in (item.get("labels") or [])
        )
        sprint_raw = item.get("sprint")
        sprint_id = ""
        if isinstance(sprint_raw, dict):
            sprint_id = str(sprint_raw.get("id") or sprint_raw.get("name") or "")
        elif item.get("sprintId"):
            sprint_id = str(item["sprintId"])
        team_raw = item.get("team")
        team_name = ""
        if isinstance(team_raw, dict):
            team_name = str(team_raw.get("name") or team_raw.get("id") or "")
        elif team_raw:
            team_name = str(team_raw)
        return Task(
            board_id=self.config.board_id,
            key=str(item["key"]),
            version=int(item.get("version", 1)),
            title=str(item.get("title", "")),
            description=str(desc),
            status=str(item.get("columnName", "")),
            labels=labels,
            task_type=str(item.get("type", "Bug")),
            assignee=str((item.get("assignee") or {}).get("name", "")) if isinstance(item.get("assignee"), dict) else "",
            url=str(item.get("url", "")),
            created_at=str(item.get("createdAt") or item.get("created_at") or ""),
            updated_at=str(item.get("updatedAt") or item.get("updated_at") or ""),
            sprint_id=sprint_id,
            team=team_name,
        )

    def _list_tasks_page(self, base_params: dict[str, Any]) -> list[Task]:
        params = dict(base_params)
        tasks: list[Task] = []
        seen_cursors: set[str] = set()
        while True:
            page = self._call("list_tasks", params)
            for item in page.get("items") or []:
                tasks.append(self._to_task(item))
            cursor = page.get("nextCursor")
            if not cursor:
                return tasks
            if cursor in seen_cursors:
                raise TrackerError("repeated pagination cursor")
            seen_cursors.add(cursor)
            params["cursor"] = cursor

    def _resolve_create_team(self) -> str:
        if self.config.create_team:
            return self.config.create_team
        if self.config.team:
            return self.config.team
        if self._default_team is not None:
            return self._default_team
        try:
            proj = self._call("get_project", {"projectKey": self.config.project})
            teams = proj.get("teams") or []
            if teams and isinstance(teams[0], dict):
                self._default_team = str(teams[0].get("name") or teams[0].get("id") or "").strip()
                return self._default_team
        except TrackerError:
            pass
        self._default_team = ""
        return ""

    def _register_team_columns(self, team_info: dict[str, Any], raw_cols: list[Any]) -> None:
        cols: set[str] = set()
        done_col = ""
        todo_col = ""
        for c in raw_cols:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name", "")).strip()
            if not name:
                continue
            cols.add(name)
            cat = str(c.get("category", "")).strip().upper()
            if cat == "DONE" and not done_col:
                done_col = name
            elif cat == "TODO" and not todo_col:
                todo_col = name
        if not cols:
            return
        self._all_columns.update(cols)
        keys = [str(k).strip() for k in (team_info.get("name"), team_info.get("id")) if k]
        for key in keys:
            self._columns_by_team[key] = cols
            if done_col:
                self._done_column_by_team[key] = done_col
            if todo_col:
                self._todo_column_by_team[key] = todo_col
        if done_col and "" not in self._done_column_by_team:
            self._done_column_by_team[""] = done_col
        if todo_col and "" not in self._todo_column_by_team:
            self._todo_column_by_team[""] = todo_col

    def _load_project_columns(self) -> None:
        if self._project_columns_loaded:
            return
        self._project_columns_loaded = True
        if not self._discover_columns or not self.config.project:
            return
        try:
            data = self._call("get_project", {"projectKey": self.config.project, "section": "columns"})
        except (TrackerError, KeyError, TypeError):
            return
        for entry in data.get("byTeam") or []:
            if not isinstance(entry, dict):
                continue
            self._register_team_columns(entry.get("team") or {}, entry.get("columns") or [])
        if data.get("columns"):
            self._register_team_columns(data.get("selectedTeam") or {}, data.get("columns") or [])

    def list_project_labels(self) -> tuple[str, ...]:
        if self._project_labels is not None:
            return self._project_labels
        if not self._discover_columns or not self.config.project:
            self._project_labels = ()
            return ()
        try:
            data = self._call("get_project", {"projectKey": self.config.project, "section": "labels"})
        except (TrackerError, KeyError, TypeError):
            self._project_labels = ()
            return ()
        names = tuple(
            str(lbl.get("name", "")).strip()
            for lbl in (data.get("labels") or [])
            if isinstance(lbl, dict) and str(lbl.get("name", "")).strip()
        )
        self._project_labels = names
        return names

    def _team_columns(self, team: str = "") -> set[str]:
        self._load_project_columns()
        t = (team or self.config.team or "").strip()
        if t and t in self._columns_by_team:
            return self._columns_by_team[t]
        return self._all_columns

    def resolve_column_for_stage(self, stage: str, *, team: str = "") -> str:
        """Resolve one of the 9 canonical pipeline stages to the best matching real Vibe column."""
        t_key = (team or self.config.team or "").strip()
        avail = self._team_columns(team)
        if stage == "done":
            cat_done = self._done_column_by_team.get(t_key) or self._done_column_by_team.get("")
            if cat_done:
                return cat_done
        elif stage == "unlabeled":
            cat_todo = self._todo_column_by_team.get(t_key) or self._todo_column_by_team.get("")
            if cat_todo:
                return cat_todo
        candidates_map: dict[str, list[str]] = {
            "unlabeled": ["Не размечено", self.config.todo, "TO DO"],
            "deferred": ["Отложено"],
            "ready": ["В очереди", self.config.todo, "TO DO"],
            "in_progress": ["В работе", self.config.progress, "IN PROGRESS"],
            "in_review": ["На ревью", self.config.review, "CODE REVIEW", "В работе", "IN PROGRESS"],
            "fixing": ["На исправлении", self.config.rework, "НА ДОРАБОТКЕ", "В работе", "IN PROGRESS"],
            "ready_to_merge": ["На мердже", self.config.review, "CODE REVIEW", "В работе", "IN PROGRESS"],
            "done": ["Готово", self.config.done, "DONE"],
            "needs_attention": ["Требует внимания", self.config.rework, "НА ДОРАБОТКЕ", "Отложено"],
        }
        candidates = [c for c in candidates_map.get(stage, [stage]) if c]
        if avail:
            for cand in candidates:
                if cand in avail:
                    return cand
            return ""
        # Fallback when column discovery was not available (e.g. unit test mock without get_project)
        legacy_defaults = {
            "unlabeled": self.config.todo,
            "deferred": "Отложено",
            "ready": "В очереди",
            "in_progress": self.config.progress,
            "in_review": self.config.review,
            "fixing": self.config.rework,
            "ready_to_merge": self.config.review,
            "done": self.config.done,
            "needs_attention": self.config.rework,
        }
        return legacy_defaults.get(stage, candidates[0] if candidates else "")

    def set_stage(self, task: Task, stage: str, *, idempotency_key: str) -> Task:
        target_col = self.resolve_column_for_stage(stage, team=task.team)
        if not target_col or target_col == task.status:
            return task
        return self.transition(task, target_col, idempotency_key=idempotency_key)

    def _resolve_column_name(self, column: str, *, team: str = "") -> str:
        """Map an explicit column name to an available column on the task's team when column catalog is known."""
        if not column:
            return ""
        avail = self._team_columns(team)
        if not avail or column in avail:
            return column
        # Map known aliases / canonical stages to an existing team column
        alias_to_stage = {
            self.config.todo: "unlabeled",
            "TO DO": "unlabeled",
            "Не размечено": "unlabeled",
            "Отложено": "deferred",
            "В очереди": "ready",
            self.config.progress: "in_progress",
            "IN PROGRESS": "in_progress",
            "В работе": "in_progress",
            "На ревью": "in_review",
            "На исправлении": "fixing",
            self.config.review: "ready_to_merge",
            "CODE REVIEW": "ready_to_merge",
            "На мердже": "ready_to_merge",
            self.config.rework: "needs_attention",
            "НА ДОРАБОТКЕ": "needs_attention",
            "Требует внимания": "needs_attention",
            self.config.done: "done",
            "DONE": "done",
            "Готово": "done",
        }
        stage = alias_to_stage.get(column)
        if stage:
            return self.resolve_column_for_stage(stage, team=team)
        return ""

    def list_pending(self) -> list[Task]:
        """Poll all TODO-category tasks across accessible teams (universal across any column names)."""
        base_params: dict[str, Any] = {
            "projectKey": self.config.project,
            "columnCategory": ["TODO"],
            "sort": "createdDesc",
            "limit": 100,
        }
        if self.config.assignee:
            base_params["assigneeId"] = self.config.assignee
        if self.config.team:
            base_params["teamId"] = self.config.team
        if self.config.labels:
            base_params["labels"] = list(self.config.labels)
        if self.config.task_types:
            base_params["type"] = list(self.config.task_types)

        if not self.use_active_sprint:
            return self._list_tasks_page(base_params)

        active_tasks: list[Task] = []
        try:
            active_tasks = self._list_tasks_page(dict(base_params, sprintId="active"))
        except TrackerError:
            active_tasks = []
        all_tasks = self._list_tasks_page(base_params)
        seen_k = {t.key for t in active_tasks}
        return active_tasks + [t for t in all_tasks if t.key not in seen_k]

    def list_sprints(
        self,
        *,
        statuses: tuple[str, ...] = ("active", "closed"),
        limit: int = 20,
    ) -> list[SprintInfo]:
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "status": list(statuses),
            "limit": limit,
        }
        if self.config.team:
            params["teamId"] = self.config.team
        data = self._call("list_sprints", params)
        out: list[SprintInfo] = []
        for sp in data.get("items") or []:
            if not isinstance(sp, dict):
                continue
            counts = sp.get("taskCounts") or {}
            out.append(
                SprintInfo(
                    id=str(sp.get("id", "")),
                    name=str(sp.get("name", "")),
                    status=str(sp.get("status", "")),
                    start_day=str(sp.get("startDay") or sp.get("startDate") or ""),
                    end_day=str(sp.get("endDay") or sp.get("endDate") or ""),
                    todo_count=int(counts.get("todo", 0)),
                    in_progress_count=int(counts.get("inProgress", 0)),
                    done_count=int(counts.get("done", 0)),
                    total_count=int(counts.get("total", 0)),
                )
            )
        return out

    def get_active_sprint(self) -> SprintInfo | None:
        items = self.list_sprints(statuses=("active",), limit=10)
        return items[0] if items else None

    def list_active_sprint_tasks(self) -> list[Task]:
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "sprintId": "active",
            "sort": "createdAsc",
            "limit": 100,
        }
        if self.config.assignee:
            params["assigneeId"] = self.config.assignee
        if self.config.team:
            params["teamId"] = self.config.team
        try:
            return self._list_tasks_page(params)
        except TrackerError:
            return []

    def _merge_updated(self, original: Task, updated: dict[str, Any], *, fallback_status: str = "") -> Task:
        mapped = self._to_task(updated)
        return Task(
            board_id=original.board_id,
            key=mapped.key or original.key,
            version=mapped.version or original.version,
            title=mapped.title or original.title,
            description=mapped.description or original.description,
            status=mapped.status or fallback_status or original.status,
            labels=mapped.labels or original.labels,
            task_type=mapped.task_type or original.task_type,
            assignee=mapped.assignee or original.assignee,
            url=mapped.url or original.url,
            created_at=mapped.created_at or original.created_at,
            updated_at=mapped.updated_at or original.updated_at,
            sprint_id=mapped.sprint_id or original.sprint_id,
            team=mapped.team or original.team,
            comments=mapped.comments or original.comments,
            metadata={**original.metadata, **mapped.metadata},
        )

    def move_to_active_sprint(self, task: Task, *, idempotency_key: str) -> Task:
        ack = self._call(
            "update_task",
            {
                "taskKey": task.key,
                "expectedVersion": task.version,
                "sprintId": "active",
                "idempotencyKey": normalize_vibe_idempotency_key(idempotency_key),
            },
        )
        updated = ack.get("task") or {}
        if updated.get("key") != task.key:
            raise TrackerError("unconfirmed sprint move")
        return self._merge_updated(task, updated)

    def get_tasks_batch(self, keys: list[str]) -> dict[str, Task]:
        """Fetch lightweight status/title metadata for up to 50 tasks per MCP call (no comments/descriptions)."""
        clean_keys = list(dict.fromkeys(k.strip() for k in keys if k and k.strip()))
        out: dict[str, Task] = {}
        for idx in range(0, len(clean_keys), 50):
            chunk = clean_keys[idx : idx + 50]
            data = self._call("get_task", {"keys": chunk})
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                t = self._to_task(item)
                if t.key:
                    out[t.key] = t
        return out

    def get_task(self, key: str) -> Task:
        data = self._call("get_task", {"keys": [key], "includeDescription": True})
        items = data.get("items") or []
        if len(items) != 1:
            raise TrackerError(f"task not readable: {key}")
        task = self._to_task(items[0])
        comments: list[str] = []
        try:
            cdata = self._call("list_task_comments", {"taskKey": key, "limit": 50})
            for c in cdata.get("items") or []:
                if not isinstance(c, dict):
                    continue
                body = c.get("content") or c.get("text") or ""
                if isinstance(body, dict):
                    body = str(body.get("value", ""))
                body_str = str(body).strip()
                if body_str:
                    comments.append(body_str)
        except TrackerError:
            pass
        if not comments:
            return task
        return Task(
            board_id=task.board_id,
            key=task.key,
            version=task.version,
            title=task.title,
            description=task.description,
            status=task.status,
            labels=task.labels,
            task_type=task.task_type,
            assignee=task.assignee,
            url=task.url,
            created_at=task.created_at,
            updated_at=task.updated_at,
            sprint_id=task.sprint_id,
            team=task.team,
            comments=tuple(comments),
            metadata=task.metadata,
        )

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        return self.set_stage(task, "in_progress", idempotency_key=idempotency_key)

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        safe_content = (content or "").strip()[:4500]
        if not safe_content:
            return
        self._call(
            "save_task_comment",
            {"taskKey": key, "content": safe_content, "idempotencyKey": normalize_vibe_idempotency_key(idempotency_key)},
        )

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        resolved = self._resolve_column_name(column, team=task.team)
        if not resolved or resolved == task.status:
            return task
        return self.update_task(task, column=resolved, idempotency_key=idempotency_key)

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
        params: dict[str, Any] = {
            "taskKey": task.key,
            "expectedVersion": task.version,
            "idempotencyKey": normalize_vibe_idempotency_key(idempotency_key),
        }
        if title is not None and title.strip():
            params["title"] = title.strip()[:200]
        if task_type is not None and task_type.strip() in ("Task", "Bug", "Story", "Feature"):
            params["type"] = task_type.strip()
        if priority is not None and priority.strip() in ("Lowest", "Low", "Medium", "High", "Highest"):
            params["priority"] = priority.strip()
        if labels is not None:
            valid = set(self.list_project_labels())
            cleaned = [str(x).strip() for x in labels if str(x).strip()]
            if valid:
                cleaned = [x for x in cleaned if x in valid]
            if cleaned:
                params["labelIds"] = list(dict.fromkeys(cleaned))
        if description is not None:
            params["description"] = description[:95000]
            params["contentFormat"] = "markdown"
        if column:
            resolved = self._resolve_column_name(column, team=task.team)
            if resolved and resolved != task.status:
                params["column"] = resolved
        mutating_keys = {"title", "type", "priority", "labelIds", "description", "column"}
        if not (mutating_keys & set(params)):
            return task
        ack = self._call("update_task", params)
        updated = ack.get("task") or {}
        if updated.get("key") != task.key or int(updated.get("version", 0)) <= task.version:
            raise TrackerError("unconfirmed task update")
        merged = self._merge_updated(task, updated, fallback_status=params.get("column") or task.status)
        if description is not None and not merged.description:
            merged = Task(
                board_id=merged.board_id,
                key=merged.key,
                version=merged.version,
                title=merged.title,
                description=description,
                status=merged.status,
                labels=merged.labels,
                task_type=merged.task_type,
                assignee=merged.assignee,
                url=merged.url,
                created_at=merged.created_at,
                updated_at=merged.updated_at,
                sprint_id=merged.sprint_id,
                team=merged.team,
                comments=merged.comments,
                metadata=merged.metadata,
            )
        return merged

    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
        idempotency_key: str = "",
        sprint_id: str = "",
    ) -> Task:
        idem = normalize_vibe_idempotency_key(idempotency_key or f"autofixer-create-{uuid.uuid4()}")
        clean_title = title.strip()[:200] or "Untitled task"
        team_id = self._resolve_create_team()
        initial_col = self.resolve_column_for_stage("unlabeled", team=team_id) or self.config.todo
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "title": clean_title,
            "description": description,
            "contentFormat": "markdown",
            "type": task_type,
            "column": initial_col,
            "idempotencyKey": idem,
        }
        if team_id:
            params["teamId"] = team_id
        if self.config.assignee:
            params["assigneeId"] = self.config.assignee
        effective_labels = list(labels or self.config.labels)
        if effective_labels:
            params["labelIds"] = effective_labels
        target_sprint = sprint_id or ("active" if self.use_active_sprint else "")
        if target_sprint:
            params["sprintId"] = target_sprint
        try:
            ack = self._call("create_task", params)
        except TrackerError as exc:
            err_msg = str(exc)
            # Retry with configured profile labels only if LLM/rule supplied an unknown labelId
            if "VALIDATION" in err_msg and labels and list(labels) != list(self.config.labels):
                safe_params = dict(params)
                if self.config.labels:
                    safe_params["labelIds"] = list(self.config.labels)
                else:
                    safe_params.pop("labelIds", None)
                safe_params["idempotencyKey"] = f"{idem}-labels"
                try:
                    ack = self._call("create_task", safe_params)
                    return self._to_task(ack.get("task") or ack)
                except TrackerError:
                    params = safe_params
            if target_sprint != "active":
                raise
            # Safe fallback to backlog when no sprint is currently active
            fallback_params = dict(params)
            fallback_params.pop("sprintId", None)
            fallback_params["idempotencyKey"] = f"{idem}-backlog"
            ack = self._call("create_task", fallback_params)
        return self._to_task(ack.get("task") or ack)
