"""Forgejo / Gitea draft PR hosting adapter (never auto-merges)."""
import base64
import json
import os
from typing import Any, Callable
import urllib.parse
import urllib.request

from ...core.models import RepoConfig
from ...core.security import redact_text
from ..workspace import resolve_target_branch_name
from .base import OpenPR, PRStatus, format_pr_body, lookup_netrc_credentials, parse_pr_number, push_branch_for_pr


class ForgejoHostingProvider:
    def __init__(self, *, http_call: Callable[[str, str, dict[str, Any] | None], Any] | None = None):
        self._http_call = http_call

    def _auth_header(self, repo_cfg: RepoConfig, base: str) -> str:
        token = os.environ.get(repo_cfg.delivery.token_env, "").strip() if repo_cfg.delivery.token_env else ""
        if token:
            return f"token {token}"
        host = (urllib.parse.urlparse(base).hostname or "").strip()
        creds = lookup_netrc_credentials(host) if host else None
        if creds is not None:
            enc = base64.b64encode(f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
            return f"Basic {enc}"
        raise RuntimeError("missing Forgejo delivery credentials (token_env or ~/.netrc)")

    def _request(self, repo_cfg: RepoConfig, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if self._http_call is not None:
            return self._http_call(method, path, body)
        base = repo_cfg.delivery.endpoint.rstrip("/")
        if not base:
            raise RuntimeError("missing Forgejo endpoint")
        auth_header = self._auth_header(repo_cfg, base)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{base}/api/v1{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": auth_header,
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else {}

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
            f"/repos/{repo_cfg.delivery.repo}/pulls",
            {
                "title": title,
                "head": branch,
                "base": target,
                "body": format_pr_body(body, sibling_prs=sibling_prs, merge_order=merge_order),
            },
        )
        return str(res["html_url"])

    def list_review_comments(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]:
        items = self._request(repo_cfg, "GET", f"/repos/{repo_cfg.delivery.repo}/issues/{pr_number}/comments")
        return [redact_text(str(item.get("body", ""))) for item in items if item.get("body")]

    def get_pr_status(self, *, repo_cfg: RepoConfig, pr_url: str) -> PRStatus:
        pr_num = parse_pr_number(pr_url)
        res = self._request(repo_cfg, "GET", f"/repos/{repo_cfg.delivery.repo}/pulls/{pr_num}")
        state = str(res.get("state") or "").lower()
        merged = bool(res.get("merged", False))
        draft = bool(res.get("draft", False))
        raw_mergeable = res.get("mergeable")
        mergeable = (state == "open") and not draft and (raw_mergeable is not False)
        return PRStatus(
            state="merged" if merged else (state or "unknown"),
            mergeable=mergeable,
            merged=merged,
            number=pr_num,
            title=redact_text(str(res.get("title") or "")),
            draft=draft,
            source_branch=str((res.get("head") or {}).get("ref") or ""),
            target_branch=str((res.get("base") or {}).get("ref") or ""),
        )

    def merge_pr(self, *, repo_cfg: RepoConfig, pr_url: str) -> dict[str, Any]:
        """Explicitly merge a PR ONLY on operator-confirmed Control API command (never auto-merged)."""
        pr_num = parse_pr_number(pr_url)
        res = self._request(
            repo_cfg,
            "POST",
            f"/repos/{repo_cfg.delivery.repo}/pulls/{pr_num}/merge",
            {"Do": "merge", "delete_branch_after_merge": False},
        )
        return {
            "provider": "forgejo",
            "number": pr_num,
            "state": "merged",
            "merge_commit": str((res or {}).get("sha") or "") if isinstance(res, dict) else "",
        }

    def list_open_prs(self, *, repo_cfg: RepoConfig, limit: int = 30) -> list[OpenPR]:
        items = self._request(
            repo_cfg,
            "GET",
            f"/repos/{repo_cfg.delivery.repo}/pulls?state=open&limit={max(1, min(50, limit))}",
        )
        out: list[OpenPR] = []
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            num = int(item.get("number") or 0)
            if not num:
                continue
            src = str((item.get("head") or {}).get("ref") or "")
            dst = str((item.get("base") or {}).get("ref") or "")
            author = str((item.get("user") or {}).get("login") or (item.get("user") or {}).get("full_name") or "")
            url = str(item.get("html_url") or "")
            out.append(
                OpenPR(
                    repo_alias=repo_cfg.alias,
                    number=num,
                    title=redact_text(str(item.get("title") or "")),
                    source_branch=src,
                    target_branch=dst,
                    author=redact_text(author),
                    updated_at=str(item.get("updated_at") or ""),
                    url=url,
                    description=redact_text(str(item.get("body") or ""))[:400],
                )
            )
        return out

    def list_pr_files(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]:
        items = self._request(repo_cfg, "GET", f"/repos/{repo_cfg.delivery.repo}/pulls/{pr_number}/files")
        paths: list[str] = []
        seen: set[str] = set()
        for item in (items if isinstance(items, list) else []):
            if not isinstance(item, dict):
                continue
            for key in ("filename", "previous_filename"):
                p = str(item.get(key) or "").strip().lstrip("/")
                if p and p not in seen:
                    seen.add(p)
                    paths.append(p)
        return paths
