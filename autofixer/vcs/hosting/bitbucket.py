"""Bitbucket Cloud draft PR hosting adapter (never auto-merges)."""
import base64
import json
import os
from typing import Any, Callable
import urllib.request

from ...core.models import RepoConfig
from ...core.security import redact_text
from ..workspace import resolve_target_branch_name
from .base import OpenPR, PRStatus, format_pr_body, lookup_netrc_credentials, parse_pr_number, push_branch_for_pr


class BitbucketHostingProvider:
    def __init__(self, *, http_call: Callable[[str, str, dict[str, Any] | None], Any] | None = None):
        self._http_call = http_call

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

    def _request(self, repo_cfg: RepoConfig, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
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
        if self._http_call is None:
            push_branch_for_pr(repo_cfg, branch)
        target = resolve_target_branch_name(repo_cfg)
        res = self._request(
            repo_cfg,
            "POST",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests",
            {
                "title": f"[DRAFT] {title}",
                "source": {"branch": {"name": branch}},
                "destination": {"branch": {"name": target}},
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

    def list_open_prs(self, *, repo_cfg: RepoConfig, limit: int = 30) -> list[OpenPR]:
        res = self._request(
            repo_cfg,
            "GET",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests?state=OPEN&pagelen={max(1, min(50, limit))}",
        )
        values = res.get("values") or [] if isinstance(res, dict) else []
        out: list[OpenPR] = []
        for item in values:
            if not isinstance(item, dict):
                continue
            num = int(item.get("id") or 0)
            if not num:
                continue
            src = str(((item.get("source") or {}).get("branch") or {}).get("name") or "")
            dst = str(((item.get("destination") or {}).get("branch") or {}).get("name") or "")
            author = str((item.get("author") or {}).get("display_name") or (item.get("author") or {}).get("nickname") or "")
            url = str(((item.get("links") or {}).get("html") or {}).get("href") or "")
            out.append(
                OpenPR(
                    repo_alias=repo_cfg.alias,
                    number=num,
                    title=redact_text(str(item.get("title") or "")),
                    source_branch=src,
                    target_branch=dst,
                    author=redact_text(author),
                    updated_at=str(item.get("updated_on") or ""),
                    url=url,
                    description=redact_text(str(item.get("description") or ""))[:400],
                )
            )
        return out

    def list_pr_files(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]:
        res = self._request(
            repo_cfg,
            "GET",
            f"/repositories/{repo_cfg.delivery.repo}/pullrequests/{pr_number}/diffstat?pagelen=100",
        )
        values = res.get("values") or [] if isinstance(res, dict) else []
        paths: list[str] = []
        seen: set[str] = set()
        for item in values:
            if not isinstance(item, dict):
                continue
            for side in ("new", "old"):
                p = str((item.get(side) or {}).get("path") or "").strip().lstrip("/")
                if p and p not in seen:
                    seen.add(p)
                    paths.append(p)
        return paths
