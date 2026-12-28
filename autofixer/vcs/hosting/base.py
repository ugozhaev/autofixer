"""Optional draft PR/MR hosting protocol and cross-repo description formatter (never auto-merges)."""
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
from typing import Any, Callable, Protocol

from ...core.models import ProjectProfile, RepoConfig
from ...core.security import redact_text
from ..workspace import git_run, resolve_target_branch_name

_PR_NUM_RE = re.compile(r"/(?:pull-requests|pulls|pull)/(\d+)(?:[/?#]|$)")


@dataclass(frozen=True)
class PRStatus:
    state: str
    mergeable: bool
    merged: bool
    number: int
    title: str = ""
    draft: bool = False
    source_branch: str = ""
    target_branch: str = ""


@dataclass(frozen=True)
class OpenPR:
    repo_alias: str
    number: int
    title: str
    source_branch: str
    target_branch: str
    author: str
    updated_at: str
    url: str
    description: str = ""
    changed_files: tuple[str, ...] = ()

    def to_prompt_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "repo": self.repo_alias,
            "number": self.number,
            "title": redact_text(self.title)[:160],
            "source_branch": redact_text(self.source_branch)[:120],
            "target_branch": redact_text(self.target_branch)[:80],
            "author": redact_text(self.author)[:80],
            "updated_at": self.updated_at[:20],
            "url": self.url,
        }
        desc = redact_text(self.description).strip()
        if desc:
            item["description"] = desc[:240]
        if self.changed_files:
            item["changed_files"] = list(self.changed_files[:25])
        return item


def parse_pr_number(pr_url: str) -> int:
    """Extract the numeric PR/MR ID from a Bitbucket, Forgejo/Gitea, or GitHub PR URL."""
    match = _PR_NUM_RE.search(str(pr_url or "").strip())
    if not match:
        raise ValueError(f"cannot parse PR number from URL: {pr_url!r}")
    return int(match.group(1))


def lookup_netrc_credentials(host_hint: str) -> tuple[str, str] | None:
    """Line-by-line ~/.netrc lookup tolerant of custom headers/comments; returns (login, password) or None."""
    netrc_path = Path.home() / ".netrc"
    if not netrc_path.is_file() or netrc_path.is_symlink():
        return None
    hint = host_hint.strip().lower()
    if not hint:
        return None
    current_match = False
    login = ""
    password = ""
    for raw_line in netrc_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            tokens = line.split()
        i = 0
        while i < len(tokens):
            key = tokens[i].lower()
            if key == "machine" and i + 1 < len(tokens):
                if current_match and login and password:
                    return login, password
                mach = tokens[i + 1].strip().lower()
                current_match = (mach == hint) or (hint in mach) or (mach in hint)
                login = ""
                password = ""
                i += 2
                continue
            if current_match and key == "login" and i + 1 < len(tokens):
                login = tokens[i + 1]
                i += 2
                continue
            if current_match and key == "password" and i + 1 < len(tokens):
                password = tokens[i + 1]
                i += 2
                continue
            i += 1
    if current_match and login and password:
        return login, password
    return None


def push_branch_for_pr(repo_cfg: RepoConfig, branch: str) -> None:
    """Push a locally published repair branch (strictly non-force) to the configured remote before opening a PR."""
    remote = repo_cfg.delivery.remote or "origin"
    git_run(repo_cfg.path.resolve(), "push", "-u", remote, branch, timeout=60)


def format_pr_body(
    base_body: str,
    *,
    sibling_prs: dict[str, str] | None = None,
    merge_order: tuple[str, ...] = (),
) -> str:
    sections = [base_body.strip()]
    if sibling_prs:
        lines = ["### Related repositories in this change"]
        for alias, url in sorted(sibling_prs.items()):
            lines.append(f"- `{alias}`: {url}")
        sections.append("\n".join(lines))
    if merge_order:
        sections.append("### Suggested merge order\n" + " -> ".join(f"`{a}`" for a in merge_order))
    sections.append("_Draft PR created by Autofixer. Merging is strictly manual._")
    return "\n\n".join(sections) + "\n"


class HostingProvider(Protocol):
    def open_draft_pr(
        self,
        *,
        repo_cfg: RepoConfig,
        branch: str,
        title: str,
        body: str,
        sibling_prs: dict[str, str] | None = None,
        merge_order: tuple[str, ...] = (),
    ) -> str: ...

    def list_review_comments(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]: ...

    def get_pr_status(self, *, repo_cfg: RepoConfig, pr_url: str) -> PRStatus: ...

    def merge_pr(self, *, repo_cfg: RepoConfig, pr_url: str) -> dict[str, Any]: ...

    def list_open_prs(self, *, repo_cfg: RepoConfig, limit: int = 30) -> list[OpenPR]: ...

    def list_pr_files(self, *, repo_cfg: RepoConfig, pr_number: int) -> list[str]: ...


def _norm_branch_name(branch: str) -> str:
    clean = (branch or "").strip()
    if clean.startswith("refs/heads/"):
        clean = clean[len("refs/heads/"):]
    return clean


def is_competing_pr_branches(source_branch: str, target_branch: str, repo_cfg: RepoConfig | None) -> bool:
    """Return True if a PR with (source_branch -> target_branch) competes with PRs targeting repo_cfg."""
    if repo_cfg is None:
        return True
    expected_target = _norm_branch_name(resolve_target_branch_name(repo_cfg))
    if not expected_target:
        return True
    src = _norm_branch_name(source_branch)
    dst = _norm_branch_name(target_branch)
    if src and src == expected_target:
        return False
    if dst and dst != expected_target:
        return False
    return True


def _is_competing_pr_for_repo(pr: OpenPR, repo_cfg: RepoConfig | None) -> bool:
    """Return True if an open PR targets the same base branch as repo_cfg (not an upstream/unrelated PR)."""
    return is_competing_pr_branches(pr.source_branch, pr.target_branch, repo_cfg)


def collect_open_prs(
    profile: ProjectProfile,
    hosting_factory: Callable[[str], HostingProvider] | None,
    *,
    exclude_task_key: str = "",
    limit_per_repo: int = 20,
    max_total: int = 30,
) -> list[OpenPR]:
    """Fail-open discovery of open PRs across all project repositories with configured delivery hosts."""
    if hosting_factory is None:
        return []
    excl_prefix = f"repair/{exclude_task_key.strip().lower()}-" if exclude_task_key.strip() else ""
    found: list[OpenPR] = []
    for alias in sorted(profile.repos):
        repo_cfg = profile.repos[alias]
        prov_name = (repo_cfg.delivery.provider or "").strip().lower()
        if not prov_name or not (repo_cfg.delivery.repo or "").strip():
            continue
        try:
            provider = hosting_factory(prov_name)
            list_fn = getattr(provider, "list_open_prs", None)
            if list_fn is None:
                continue
            prs = list_fn(repo_cfg=repo_cfg, limit=limit_per_repo)
        except Exception:
            continue
        for pr in prs:
            branch_low = (pr.source_branch or "").strip().lower()
            if excl_prefix and branch_low.startswith(excl_prefix):
                continue
            if not _is_competing_pr_for_repo(pr, repo_cfg):
                continue
            found.append(pr)
    found.sort(key=lambda p: (p.updated_at or "", p.repo_alias, p.number), reverse=True)
    return found[:max_total]


def find_open_pr_file_overlaps(
    profile: ProjectProfile,
    open_prs: list[OpenPR],
    target_files_by_repo: dict[str, list[str]],
    hosting_factory: Callable[[str], HostingProvider] | None,
) -> list[tuple[OpenPR, list[str]]]:
    """Deterministically detect exact file overlaps between planned/candidate edits and open external PRs."""
    if not open_prs or not target_files_by_repo:
        return []
    overlaps: list[tuple[OpenPR, list[str]]] = []
    for pr in open_prs:
        if (pr.source_branch or "").strip().lower().startswith("repair/"):
            continue
        repo_cfg = profile.repos.get(pr.repo_alias)
        if not _is_competing_pr_for_repo(pr, repo_cfg):
            continue
        wanted = {p.strip().lstrip("/") for p in target_files_by_repo.get(pr.repo_alias, []) if p.strip()}
        if not wanted:
            continue
        pr_files: list[str] = list(pr.changed_files)
        if not pr_files and hosting_factory is not None:
            if repo_cfg is not None and repo_cfg.delivery.provider:
                try:
                    provider = hosting_factory(repo_cfg.delivery.provider)
                    files_fn = getattr(provider, "list_pr_files", None)
                    if files_fn is not None:
                        pr_files = files_fn(repo_cfg=repo_cfg, pr_number=pr.number)
                except Exception:
                    pr_files = []
        norm_pr_files = {p.strip().lstrip("/") for p in pr_files if p.strip()}
        common = sorted(wanted & norm_pr_files)
        if common:
            overlaps.append((pr, common))
    return overlaps
