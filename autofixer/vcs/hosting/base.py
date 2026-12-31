"""PR/MR hosting protocol and cross-repo description formatter."""
from dataclasses import dataclass
from pathlib import Path
import re
import shlex
from typing import Any, Protocol

from ...core.models import RepoConfig
from ...core.resilience import retry_transient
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


def push_branch_for_pr(
    repo_cfg: RepoConfig,
    branch: str,
    *,
    retry_delays: tuple[float, ...] = (2.0, 5.0),
) -> None:
    """Push a locally published repair branch (strictly non-force) to the configured remote before opening a PR."""
    remote = repo_cfg.delivery.remote or "origin"
    retry_transient(
        lambda: git_run(repo_cfg.path.resolve(), "push", "-u", remote, branch, timeout=60),
        max_attempts=len(retry_delays) + 1,
        delays=retry_delays,
    )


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
    sections.append("_PR created by Autofixer._")
    return "\n\n".join(sections) + "\n"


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
