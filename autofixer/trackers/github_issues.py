"""GitHub Issues tracker adapter (lockless board relying on internal lease ownership)."""
import json
import os
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from ..core.models import Task, TrackerConfig
from .base import TrackerCapabilities, TrackerError


class GitHubIssuesTracker:
    def __init__(
        self,
        config: TrackerConfig,
        *,
        http_call: Callable[[str, str, dict[str, Any] | None], Any] | None = None,
    ):
        self.config = config
        self.capabilities = TrackerCapabilities(
            optimistic_locking=False,
            idempotency_keys=False,
            supports_create=True,
        )
        self._http_call = http_call
        self._resolved_assignee: str | None = None

    def _resolve_assignee(self) -> str:
        raw = (self.config.assignee or "").strip()
        if not raw:
            return ""
        if raw.lower() != "me":
            return raw
        if self._resolved_assignee is None:
            user = self._request("GET", "/user")
            login = str((user or {}).get("login") or "").strip() if isinstance(user, dict) else ""
            if not login:
                raise TrackerError("failed to resolve github authenticated user login for assignee='me'")
            self._resolved_assignee = login
        return self._resolved_assignee

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if self._http_call is not None:
            return self._http_call(method, path, body)
        base = (self.config.endpoint or "https://api.github.com").rstrip("/")
        token = os.environ.get(self.config.token_env, "").strip() if self.config.token_env else ""
        if not token:
            raise TrackerError(f"missing github token in env var {self.config.token_env!r}")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "autofixer",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise TrackerError(f"github API error: {exc}") from exc

    def _to_task(self, issue: dict[str, Any]) -> Task:
        labels = tuple(lbl["name"] if isinstance(lbl, dict) else str(lbl) for lbl in (issue.get("labels") or []))
        raw_state = str(issue.get("state") or "").strip().lower()
        if raw_state == "closed":
            status = "closed"
        else:
            status = self.config.todo
            for candidate in (self.config.progress, self.config.review, self.config.rework):
                if candidate in labels:
                    status = candidate
                    break
        num = int(issue["number"])
        assignee_obj = issue.get("assignee")
        assignee_login = str(assignee_obj.get("login") or "") if isinstance(assignee_obj, dict) else ""
        return Task(
            board_id=self.config.board_id,
            key=f"GH-{num}",
            version=1,
            title=str(issue.get("title", "")),
            description=str(issue.get("body") or ""),
            status=status,
            labels=labels,
            assignee=assignee_login,
            url=str(issue.get("html_url", "")),
            created_at=str(issue.get("created_at") or ""),
            metadata={"issue_number": num},
        )

    def list_pending(self) -> list[Task]:
        q = {"state": "open", "per_page": "50", "sort": "created", "direction": "desc"}
        assignee = self._resolve_assignee()
        if assignee:
            q["assignee"] = assignee
        if self.config.labels:
            q["labels"] = ",".join(self.config.labels)
        qs = urllib.parse.urlencode(q)
        issues = self._request("GET", f"/repos/{self.config.repo}/issues?{qs}")
        result = []
        for issue in issues:
            if "pull_request" in issue:
                continue
            task = self._to_task(issue)
            if task.status != "closed":
                result.append(task)
        return result

    def get_task(self, key: str) -> Task:
        num = int(key.removeprefix("GH-"))
        task = self._to_task(self._request("GET", f"/repos/{self.config.repo}/issues/{num}"))
        comments: list[str] = []
        try:
            raw_comments = self._request("GET", f"/repos/{self.config.repo}/issues/{num}/comments?per_page=50")
            if isinstance(raw_comments, list):
                for c in raw_comments:
                    if isinstance(c, dict) and str(c.get("body") or "").strip():
                        comments.append(str(c["body"]).strip())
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
            comments=tuple(comments),
            metadata=task.metadata,
        )

    def claim(self, task: Task, *, idempotency_key: str) -> Task:
        return self.transition(task, self.config.progress, idempotency_key=idempotency_key)

    def post_comment(self, key: str, content: str, *, idempotency_key: str) -> None:
        num = int(key.removeprefix("GH-"))
        self._request("POST", f"/repos/{self.config.repo}/issues/{num}/comments", {"body": content})

    def transition(self, task: Task, column: str, *, idempotency_key: str) -> Task:
        num = int(task.key.removeprefix("GH-"))
        state_labels = {self.config.progress, self.config.review, self.config.rework}
        new_labels = [lbl for lbl in task.labels if lbl not in state_labels]
        done_targets = {"closed", "done", self.config.done.strip().lower()}
        closing = column.strip().lower() in done_targets
        patch_body: dict[str, Any]
        if closing:
            new_labels = [lbl for lbl in new_labels if lbl != self.config.todo]
            patch_body = {"state": "closed", "labels": new_labels}
            effective_status = "closed"
        else:
            if column != self.config.todo:
                new_labels.append(column)
            patch_body = {"labels": new_labels}
            if task.status.strip().lower() == "closed":
                patch_body["state"] = "open"
            effective_status = column
        updated = self._request("PATCH", f"/repos/{self.config.repo}/issues/{num}", patch_body)
        t = self._to_task(updated)
        return Task(
            board_id=t.board_id,
            key=t.key,
            version=task.version + 1,
            title=t.title,
            description=t.description,
            status=effective_status,
            labels=tuple(new_labels),
            url=t.url,
            metadata=t.metadata,
        )

    def create_task(
        self,
        *,
        title: str,
        description: str,
        labels: tuple[str, ...] = (),
        task_type: str = "Bug",
    ) -> Task:
        payload: dict[str, Any] = {"title": title, "body": description, "labels": list(labels or self.config.labels)}
        assignee = self._resolve_assignee()
        if assignee:
            payload["assignees"] = [assignee]
        created = self._request("POST", f"/repos/{self.config.repo}/issues", payload)
        return self._to_task(created)
