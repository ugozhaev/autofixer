"""Shared multi-repo PR merge preflight, sequential merge executor, and auto-merge policy gate."""
from dataclasses import dataclass
from typing import Any, Callable

from ..core.models import PatchSet, ProjectProfile, WorkType
from ..core.security import redact_text
from ..vcs.publish import check_merge_conflicts
from ..vcs.workspace import path_matches_any
from ..workflows.self_repair import FROZEN_SAFETY_PATTERNS


@dataclass(frozen=True)
class AutoMergeDecision:
    eligible: bool
    reason: str
    matched_paths: tuple[str, ...] = ()


def count_diff_changed_lines(unified_diff: str) -> int:
    total = 0
    for line in (unified_diff or "").splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            total += 1
    return total


def evaluate_auto_merge_eligibility(
    profile: ProjectProfile,
    *,
    patch: PatchSet,
    work_type: WorkType,
    verify_passed: bool,
    review_approved: bool,
    pr_urls: dict[str, str],
) -> AutoMergeDecision:
    """Decide whether a verified, reviewed, conflict-free PR chain may be merged automatically."""
    mode = profile.autonomy.auto_merge
    if mode == "off":
        return AutoMergeDecision(eligible=False, reason="auto_merge is disabled (off)")
    if not pr_urls:
        return AutoMergeDecision(eligible=False, reason="no PR links to merge")
    if not verify_passed:
        return AutoMergeDecision(eligible=False, reason="offline verification did not pass")
    if not review_approved:
        return AutoMergeDecision(eligible=False, reason="independent review did not approve")
    if profile.mode == "self_repair" and not profile.autonomy.allow_auto_merge_self_repair:
        return AutoMergeDecision(eligible=False, reason="self_repair auto_merge is disabled by policy")

    changed_qpaths: list[str] = []
    human_hits: list[str] = []
    frozen_hits: list[str] = []
    for alias, files in sorted(patch.files_by_repo.items()):
        for rel in sorted(files):
            qpath = f"{alias}/{rel}"
            changed_qpaths.append(qpath)
            if profile.autonomy.require_human_merge_paths and (
                path_matches_any(rel, profile.autonomy.require_human_merge_paths)
                or path_matches_any(qpath, profile.autonomy.require_human_merge_paths)
            ):
                human_hits.append(qpath)
            if profile.mode == "self_repair" and path_matches_any(rel, FROZEN_SAFETY_PATTERNS):
                frozen_hits.append(qpath)

    if frozen_hits:
        return AutoMergeDecision(
            eligible=False,
            reason=f"touches frozen self-repair safety paths: {', '.join(frozen_hits)}",
            matched_paths=tuple(frozen_hits),
        )
    if human_hits:
        return AutoMergeDecision(
            eligible=False,
            reason=f"touches require_human_merge_paths: {', '.join(human_hits)}",
            matched_paths=tuple(human_hits),
        )

    if mode == "low_risk":
        if work_type == "feature":
            return AutoMergeDecision(eligible=False, reason="work_type=feature requires human merge in low_risk mode")
        if len(changed_qpaths) > profile.autonomy.auto_merge_max_files:
            return AutoMergeDecision(
                eligible=False,
                reason=f"changed files ({len(changed_qpaths)}) exceed auto_merge_max_files ({profile.autonomy.auto_merge_max_files})",
            )
        changed_lines = count_diff_changed_lines(patch.unified_diff)
        if changed_lines > profile.autonomy.auto_merge_max_lines:
            return AutoMergeDecision(
                eligible=False,
                reason=f"changed lines ({changed_lines}) exceed auto_merge_max_lines ({profile.autonomy.auto_merge_max_lines})",
            )

    return AutoMergeDecision(eligible=True, reason=f"policy auto_merge={mode} satisfied")


def preflight_run_merge_chain(
    profile: ProjectProfile,
    *,
    pr_urls: dict[str, str],
    branch: str,
    hosting_factory: Callable[[str], Any],
) -> tuple[list[str], dict[str, dict[str, Any]], list[str]]:
    """Inspect merge-tree conflicts and live hosting PR status in configured merge_order."""
    order = [a for a in profile.cross_repo.merge_order if a in pr_urls] + [
        a for a in sorted(pr_urls) if a not in profile.cross_repo.merge_order
    ]
    repos_info: dict[str, dict[str, Any]] = {}
    blockers: list[str] = []

    for alias in order:
        repo_cfg = profile.repos.get(alias)
        url = pr_urls[alias]
        if repo_cfg is None:
            blockers.append(f"{alias}: unknown repository in profile")
            repos_info[alias] = {"url": url, "error": "unknown repository"}
            continue
        if not repo_cfg.delivery.provider:
            blockers.append(f"{alias}: missing delivery provider")
            repos_info[alias] = {"url": url, "error": "missing delivery provider"}
            continue

        conflict_files: list[str] = []
        has_conflicts = False
        local_merged = False
        if branch and repo_cfg.path.expanduser().is_dir():
            try:
                mc = check_merge_conflicts(repo_cfg, branch, fetch=True)
                has_conflicts = mc.has_conflicts
                local_merged = mc.already_merged
                conflict_files = list(mc.conflicting_files)
            except Exception:
                pass

        try:
            provider = hosting_factory(repo_cfg.delivery.provider)
            st = provider.get_pr_status(repo_cfg=repo_cfg, pr_url=url)
        except Exception as exc:
            err = redact_text(str(exc))[:200]
            blockers.append(f"{alias}: failed to query PR status ({err})")
            repos_info[alias] = {"url": url, "error": err}
            continue

        is_merged = bool(st.merged or local_merged)
        if not is_merged:
            if has_conflicts:
                files_s = ", ".join(conflict_files) or "merge conflict"
                blockers.append(f"{alias}: merge conflict ({files_s})")
            if st.draft:
                blockers.append(f"{alias}: PR #{st.number} is still marked draft/WIP")
            if not st.mergeable:
                blockers.append(f"{alias}: PR #{st.number} is not mergeable (state={st.state})")

        repos_info[alias] = {
            "url": url,
            "number": st.number,
            "state": "merged" if is_merged else st.state,
            "merged": is_merged,
            "mergeable": bool(st.mergeable and not has_conflicts),
            "draft": bool(st.draft),
            "has_conflicts": has_conflicts,
            "conflicting_files": conflict_files,
        }
    return order, repos_info, blockers


def execute_run_merge_chain(
    profile: ProjectProfile,
    *,
    pr_urls: dict[str, str],
    branch: str,
    hosting_factory: Callable[[str], Any],
) -> dict[str, Any]:
    """Run preflight and merge every open PR sequentially in configured merge_order."""
    order, repos_info, blockers = preflight_run_merge_chain(
        profile,
        pr_urls=pr_urls,
        branch=branch,
        hosting_factory=hosting_factory,
    )
    if blockers:
        return {
            "merged": False,
            "ready": False,
            "order": order,
            "repos": repos_info,
            "results": {},
            "blockers": blockers,
        }

    merge_results: dict[str, dict[str, Any]] = {}
    for alias in order:
        info = repos_info[alias]
        if info.get("merged"):
            merge_results[alias] = {"status": "already_merged", "url": pr_urls[alias]}
            continue
        repo_cfg = profile.repos[alias]
        try:
            provider = hosting_factory(repo_cfg.delivery.provider)
            mres = provider.merge_pr(repo_cfg=repo_cfg, pr_url=pr_urls[alias])
            merge_results[alias] = {"status": "merged", "url": pr_urls[alias], **mres}
        except Exception as exc:
            err = redact_text(str(exc))[:240]
            merge_results[alias] = {"status": "failed", "url": pr_urls[alias], "error": err}
            return {
                "merged": False,
                "ready": False,
                "order": order,
                "repos": repos_info,
                "results": merge_results,
                "blockers": [f"{alias}: merge failed ({err})"],
                "failed_repo": alias,
                "error": err,
            }

    return {
        "merged": True,
        "ready": True,
        "order": order,
        "repos": repos_info,
        "results": merge_results,
        "blockers": [],
    }
