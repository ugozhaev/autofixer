"""Configurable MCP-over-HTTP Vibe tracker adapter (endpoint & credentials supplied externally)."""
import json
import os
from typing import Any, Callable
import urllib.error
import urllib.request

from ..core.models import Task, TrackerConfig
from .base import ConflictError, TrackerCapabilities, TrackerError


class VibeTracker:
    """Adapter for Vibe boards supporting optimistic version locking and idempotency keys."""

    def __init__(
        self,
        config: TrackerConfig,
        *,
        transport: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.config = config
        self.capabilities = TrackerCapabilities(
            optimistic_locking=True,
            idempotency_keys=True,
            supports_create=True,
        )
        self._transport = transport

    def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport(tool, arguments)
        if not self.config.endpoint:
            raise TrackerError("vibe tracker.endpoint must be configured in external profile")
        token = os.environ.get(self.config.token_env, "").strip() if self.config.token_env else ""
        if not token:
            raise TrackerError(f"missing vibe auth token in env var {self.config.token_env!r}")
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        ).encode("utf-8")
        req = urllib.request.Request(
            self.config.endpoint,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 409:
                raise ConflictError("vibe version conflict") from exc
            raise TrackerError(f"vibe HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise TrackerError(f"vibe request failed: {exc}") from exc
        result = data.get("result") or {}
        if result.get("isError"):
            text = str(result)
            if "CONFLICT" in text.upper() or "VERSION" in text.upper():
                raise ConflictError("vibe conflict")
            raise TrackerError("vibe tool error")
        return result.get("structuredContent") or {}

    def _to_task(self, item: dict[str, Any]) -> Task:
        desc = item.get("description", "")
        if isinstance(desc, dict):
            desc = str(desc.get("value", ""))
        labels = tuple(
            lbl["name"] if isinstance(lbl, dict) else str(lbl)
            for lbl in (item.get("labels") or [])
        )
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
        )

    def list_pending(self) -> list[Task]:
        params: dict[str, Any] = {
            "projectKey": self.config.project,
            "column": self.config.todo,
            "sort": "createdAsc",
            "limit": 100,
        }
        if self.config.team:
            params["teamId"] = self.config.team
        if self.config.labels:
            params["labels"] = list(self.config.labels)
        if self.config.task_types:
            params["type"] = list(self.config.task_types)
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

    def get_task(self, key: str) -> Task:
        data = self._call("get_task", {"keys": [key], "includeDescription": True})
        items = data.get("items") or []
        if len(items) != 1:
            raise TrackerError(f"task not readable: {key}")
        return self._to_task(items[0])

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        return self.transition(task, self.config.progress, idempotency_key=idempotency_key)

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        self._call("save_task_comment", {"taskKey": key, "content": content, "idempotencyKey": idempotency_key})

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        ack = self._call(
            "update_task",
            {
                "taskKey": task.key,
                "expectedVersion": task.version,
                "column": column,
                "idempotencyKey": idempotency_key,
            },
        )
        updated = ack.get("task") or {}
        if updated.get("key") != task.key or int(updated.get("version", 0)) <= task.version:
            raise TrackerError("unconfirmed transition")
        return self._to_task(updated)

    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
    ) -> Task:
        ack = self._call(
            "create_task",
            {
                "projectKey": self.config.project,
                "title": title,
                "description": description,
                "labels": list(labels or self.config.labels),
                "type": task_type,
                "column": self.config.todo,
            },
        )
        return self._to_task(ack.get("task") or ack)
