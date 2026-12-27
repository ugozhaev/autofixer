"""Bitbucket Cloud draft PR hosting adapter (never auto-merges)."""
import json
import os
from typing import Any, Callable
import urllib.request

from ...core.models import RepoConfig
from ...core.security import redact_text
from .base import format_pr_body


class BitbucketHostingProvider:
    def __init__(self, *, http_call: Callable[[str, str, dict[str, Any] | None], Any] | None = None):
        self._http_call = http_call

    def _request(self, repo_cfg: RepoConfig, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if self._http_call is not None:
            return self._http_call(method, path, body)
        base = (repo_cfg.delivery.endpoint or "https://api.bitbucket.org/2.0").rstrip("/")
        token = os.environ.get(repo_cfg.delivery.token_env, "").strip() if repo_cfg.delivery.token_env else ""
        if not token:
            raise RuntimeError("missing Bitbucket delivery token")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def open_draft_pr(
        self,
        *,
        repo_cfg: RepoConfig,
        branch: str,
        title: str,
        body: str,
        sibling_prs: dict[str, str] | None = None,
        merge_order: tuple[str, ...] = (),
    ) -> str:
        res = self._request(
            repo_cfg,
            "POST",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests",
            {
                "title": f"[DRAFT] {title}",
                "source": {"branch": {"name": branch}},
                "destination": {"branch": {"name": repo_cfg.base}},
                "description": format_pr_body(body, sibling_prs=sibling_prs, merge_order=merge_order),
                "close_source_branch": False,
            },
        )
        return str(res["links"]["html"]["href"])

    def list_review_comments(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]:
        res = self._request(repo_cfg, "GET", f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_number}/comments")
        values = res.get("values") or []
        return [
            redact_text(str((item.get("content") or {}).get("raw", "")))
            for item in values
            if (item.get("content") or {}).get("raw")
        ]
