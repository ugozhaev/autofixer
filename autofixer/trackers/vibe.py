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
    ):
        self.config = config
        self.use_active_sprint = use_active_sprint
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

    def list_pending(self) -> list[Task]:
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "column": self.config.todo,
            "sort": "createdAsc",
            "limit": 100,
        }
        if self.config.assignee:
            params["assigneeId"] = self.config.assignee
        if self.config.team:
            params["teamId"] = self.config.team
        if self.config.labels:
            params["labels"] = list(self.config.labels)
        if self.config.task_types:
            params["type"] = list(self.config.task_types)
        if not self.use_active_sprint:
            return self._list_tasks_page(params)

        active_tasks: list[Task] = []
        try:
            active_tasks = self._list_tasks_page(dict(params, sprintId="active"))
        except TrackerError:
            active_tasks = []
        all_tasks = self._list_tasks_page(params)
        seen = {t.key for t in active_tasks}
        return active_tasks + [t for t in all_tasks if t.key not in seen]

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
            comments=tuple(comments),
            metadata=task.metadata,
        )

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        return self.transition(task, self.config.progress, idempotency_key=idempotency_key)

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        self._call(
            "save_task_comment",
            {"taskKey": key, "content": content, "idempotencyKey": normalize_vibe_idempotency_key(idempotency_key)},
        )

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        return self.update_task(task, column=column, idempotency_key=idempotency_key)

    def update_task(
        self,
        task: Task,
        *,
        description: str | None = None,
        column: str | None = None,
        idempotency_key: str,
    ) -> Task:
        params: dict[str, Any] = {
            "taskKey": task.key,
            "expectedVersion": task.version,
            "idempotencyKey": normalize_vibe_idempotency_key(idempotency_key),
        }
        if description is not None:
            params["description"] = description
            params["contentFormat"] = "markdown"
        if column:
            params["column"] = column
        if "description" not in params and "column" not in params:
            return task
        ack = self._call("update_task", params)
        updated = ack.get("task") or {}
        if updated.get("key") != task.key or int(updated.get("version", 0)) <= task.version:
            raise TrackerError("unconfirmed task update")
        merged = self._merge_updated(task, updated, fallback_status=column or task.status)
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
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "title": clean_title,
            "description": description,
            "contentFormat": "markdown",
            "type": task_type,
            "column": self.config.todo,
            "idempotencyKey": idem,
        }
        team_id = self._resolve_create_team()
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
