"""Bitbucket Cloud draft PR hosting adapter (never auto-merges)."""
import base64
import json
import os
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from ...core.models import RepoConfig
from ...core.resilience import retry_transient
from ...core.security import redact_text
from ..workspace import resolve_target_branch_name
from .base import PRStatus, format_pr_body, lookup_netrc_credentials, parse_pr_number, push_branch_for_pr


class BitbucketHostingProvider:
    def __init__(
        self,
        *,
        http_call: Callable[[str, str, dict[str, Any] | None], Any] | None = None,
        retry_delays: tuple[float, ...] = (1.0, 3.0),
    ):
        self._http_call = http_call
        self._retry_delays = retry_delays

    def _auth_header(self, repo_cfg: RepoConfig) -> str:
        token = os.environ.get(repo_cfg.delivery.token_env, "").strip() if repo_cfg.delivery.token_env else ""
        if token:
            if ":" in token:
                enc = base64.b64encode(token.encode("utf-8")).decode("ascii")
                return f"Basic {enc}"
            return f"Bearer {token}"
        creds = lookup_netrc_credentials("bitbucket")
        if creds is not None:
            enc = base64.b64encode(f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
            return f"Basic {enc}"
        raise RuntimeError("missing Bitbucket delivery credentials (token_env or ~/.netrc)")

    def _request_once(self, repo_cfg: RepoConfig, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if self._http_call is not None:
            return self._http_call(method, path, body)
        base = (repo_cfg.delivery.endpoint or "https://api.bitbucket.org/2.0").rstrip("/")
        auth_header = self._auth_header(repo_cfg)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": auth_header,
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _request(self, repo_cfg: RepoConfig, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        return retry_transient(
            lambda: self._request_once(repo_cfg, method, path, body),
            max_attempts=len(self._retry_delays) + 1,
            delays=self._retry_delays,
        )

    def find_open_pr(self, *, repo_cfg: RepoConfig, branch: str, target: str) -> str | None:
        """Look up an existing open PR for (branch -> target) to make open_draft_pr idempotent."""
        q = urllib.parse.quote(f'state="OPEN" AND source.branch.name="{branch}"')
        res = self._request(
            repo_cfg,
            "GET",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests?q={q}&pagelen=20",
        )
        values = res.get("values") if isinstance(res, dict) else None
        if not isinstance(values, list):
            return None
        for item in values:
            if not isinstance(item, dict):
                continue
            src = str(((item.get("source") or {}).get("branch") or {}).get("name") or "")
            dst = str(((item.get("destination") or {}).get("branch") or {}).get("name") or "")
            if src == branch and (not target or dst == target):
                href = str(((item.get("links") or {}).get("html") or {}).get("href") or "")
                if href:
                    return href
        return None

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
        if self._http_call is None:
            push_branch_for_pr(repo_cfg, branch)
        target = resolve_target_branch_name(repo_cfg)
        try:
            res = self._request(
                repo_cfg,
                "POST",
                f"/repositories/{repo_cfg.delivery.repo}/pullrequests",
                {
                    "title": title,
                    "source": {"branch": {"name": branch}},
                    "destination": {"branch": {"name": target}},
                    "description": format_pr_body(body, sibling_prs=sibling_prs, merge_order=merge_order),
                    "close_source_branch": False,
                },
            )
            return str(res["links"]["html"]["href"])
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            try:
                existing = self.find_open_pr(repo_cfg=repo_cfg, branch=branch, target=target)
                if existing:
                    return existing
            except Exception:
                pass
            raise

    def list_review_comments(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]:
        res = self._request(repo_cfg, "GET", f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_number}/comments")
        values = res.get("values") or []
        return [
            redact_text(str((item.get("content") or {}).get("raw", "")))
            for item in values
            if (item.get("content") or {}).get("raw")
        ]

    def get_pr_status(self, *, repo_cfg: RepoConfig, pr_url: str) -> PRStatus:
        pr_id = parse_pr_number(pr_url)
        res = self._request(repo_cfg, "GET", f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_id}")
        state = str(res.get("state") or "").upper()
        merged = state == "MERGED"
        draft = bool(res.get("draft", False))
        mergeable = (state == "OPEN") and not draft
        return PRStatus(
            state=state.lower() or "unknown",
            mergeable=mergeable,
            merged=merged,
            number=pr_id,
            title=redact_text(str(res.get("title") or "")),
            draft=draft,
            source_branch=str(((res.get("source") or {}).get("branch") or {}).get("name") or ""),
            target_branch=str(((res.get("destination") or {}).get("branch") or {}).get("name") or ""),
        )

    def merge_pr(self, *, repo_cfg: RepoConfig, pr_url: str) -> dict[str, Any]:
        """Explicitly merge a PR ONLY on operator-confirmed Control API command (never auto-merged)."""
        pr_id = parse_pr_number(pr_url)
        res = self._request(
            repo_cfg,
            "POST",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_id}/merge",
            {"merge_strategy": "merge_commit", "close_source_branch": False},
        )
        return {
            "provider": "bitbucket",
            "number": pr_id,
            "state": str(res.get("state") or "MERGED").lower(),
            "merge_commit": str((res.get("merge_commit") or {}).get("hash") or ""),
        }

    def close_pr(self, *, repo_cfg: RepoConfig, pr_url: str, reason: str = "") -> dict[str, Any]:
        """Decline an open PR on Bitbucket (idempotent: skips already merged/declined PRs)."""
        pr_id = parse_pr_number(pr_url)
        st = self.get_pr_status(repo_cfg=repo_cfg, pr_url=pr_url)
        if st.state != "open":
            return {
                "provider": "bitbucket",
                "number": pr_id,
                "state": st.state,
                "closed": False,
                "already_closed": True,
            }
        res = self._request(
            repo_cfg,
            "POST",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_id}/decline",
            {},
        )
        _ = reason
        return {
            "provider": "bitbucket",
            "number": pr_id,
            "state": str((res or {}).get("state") or "DECLINED").lower() if isinstance(res, dict) else "declined",
            "closed": True,
            "already_closed": False,
        }
