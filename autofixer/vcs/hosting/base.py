"""Optional draft PR/MR hosting protocol and cross-repo description formatter (never auto-merges)."""
from typing import Protocol

from ...core.models import RepoConfig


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
