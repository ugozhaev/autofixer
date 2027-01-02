"""Shared multi-repo PR merge preflight, sequential merge executor, auto-merge gate, and safe revert chain."""
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable

from ..core.models import PatchSet, ProjectProfile, WorkType
from ..core.security import redact_text
from ..vcs.hosting.base import push_branch_for_pr
from ..vcs.publish import check_merge_conflicts
from ..vcs.workspace import git_run, path_matches_any, resolve_base_ref
from ..workflows.self_repair import FROZEN_SAFETY_PATTERNS

DEFAULT_HIGH_RISK_MERGE_PATTERNS: tuple[str, ...] = (
    "**/migrations/**",
    "**/migration/**",
    "**/*migration*.sql",
    "**/*.sql",
    ".drone.yml",
    "**/.drone.yml",
    ".github/workflows/**",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "**/Dockerfile*",
    "**/deploy/**",
    "**/*.service",
    "**/*.timer",
)

_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _is_test_path(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    parts = [p for p in low.split("/") if p]
    if any(p in ("test", "tests", "__tests__", "spec", "specs") for p in parts[:-1]):
        return True
    name = parts[-1] if parts else low
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", "_test.php", "test.php", ".test.js", ".test.ts", ".spec.js", ".spec.ts"))
    )


def match_forbidden_topic(text: str, forbidden_topics: tuple[str, ...]) -> str:
    """Return the first matched forbidden topic keyword/phrase at a word start (case-insensitive) or empty string."""
    if not forbidden_topics:
        return ""
    hay = (text or "").lower()
    if not hay.strip():
        return ""
    for topic in forbidden_topics:
        needle = (topic or "").strip().lower()
        if not needle:
            continue
        if re.search(r"(?<![0-9a-zA-Zа-яА-ЯёЁ_])" + re.escape(needle), hay):
            return needle
    return ""


@dataclass(frozen=True)
class AutoMergeDecision:
    eligible: bool
    reason: str
    matched_paths: tuple[str, ...] = ()
    prod_files_count: int = 0
    test_files_count: int = 0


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
    staging_passed: bool = True,
    circuit_breaker_tripped: bool = False,
) -> AutoMergeDecision:
    """Decide whether a verified, reviewed, conflict-free PR chain may be merged automatically."""
    del work_type
    prod_files = 0
    test_files = 0
    human_hits: list[str] = []
    high_risk_hits: list[str] = []
    frozen_hits: list[str] = []
    for alias, files in sorted(patch.files_by_repo.items()):
        for rel in sorted(files):
            qpath = f"{alias}/{rel}"
            is_test = _is_test_path(rel)
            if is_test:
                test_files += 1
            else:
                prod_files += 1
            if profile.autonomy.require_human_merge_paths and (
                path_matches_any(rel, profile.autonomy.require_human_merge_paths)
                or path_matches_any(qpath, profile.autonomy.require_human_merge_paths)
            ):
                human_hits.append(qpath)
            if not is_test and (
                path_matches_any(rel, DEFAULT_HIGH_RISK_MERGE_PATTERNS)
                or path_matches_any(qpath, DEFAULT_HIGH_RISK_MERGE_PATTERNS)
            ):
                high_risk_hits.append(qpath)
            if profile.mode == "self_repair" and path_matches_any(rel, FROZEN_SAFETY_PATTERNS):
                frozen_hits.append(qpath)

    mode = profile.autonomy.auto_merge
    if mode == "off":
        return AutoMergeDecision(
            eligible=False,
            reason="auto_merge is disabled (off)",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if circuit_breaker_tripped:
        return AutoMergeDecision(
            eligible=False,
            reason="auto_merge circuit breaker is paused after post-merge failure",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if not pr_urls:
        return AutoMergeDecision(
            eligible=False,
            reason="no PR links to merge",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if not verify_passed:
        return AutoMergeDecision(
            eligible=False,
            reason="offline verification did not pass",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if not review_approved:
        return AutoMergeDecision(
            eligible=False,
            reason="independent review did not approve",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if not staging_passed:
        return AutoMergeDecision(
            eligible=False,
            reason="pre-merge staging verification did not pass",
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if frozen_hits:
        return AutoMergeDecision(
            eligible=False,
            reason=f"touches frozen self-repair safety paths: {', '.join(frozen_hits)}",
            matched_paths=tuple(frozen_hits),
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if human_hits:
        return AutoMergeDecision(
            eligible=False,
            reason=f"touches require_human_merge_paths: {', '.join(human_hits)}",
            matched_paths=tuple(human_hits),
            prod_files_count=prod_files,
            test_files_count=test_files,
        )
    if mode == "safe" and high_risk_hits:
        return AutoMergeDecision(
            eligible=False,
            reason=f"touches high-risk migration/deploy paths: {', '.join(high_risk_hits)}",
            matched_paths=tuple(high_risk_hits),
            prod_files_count=prod_files,
            test_files_count=test_files,
        )

    return AutoMergeDecision(
        eligible=True,
        reason=f"policy auto_merge={mode} satisfied",
        prod_files_count=prod_files,
        test_files_count=test_files,
    )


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


def create_revert_pr_chain(
    profile: ProjectProfile,
    *,
    run: dict[str, Any],
    reason: str = "",
    hosting_factory: Callable[[str], Any] | None = None,
    push_remote: bool = True,
) -> dict[str, Any]:
    """Create a clean revert branch & PR (never force-pushing) for every repo touched by a merged run."""
    raw_repos = run.get("repos")
    commits_map: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
    task_key = str(run.get("task_key") or "task")
    run_id = str(run.get("run_id") or "")
    short_id = _SLUG_RE.sub("", run_id.lower())[:8] or "revert"
    key_slug = _SLUG_RE.sub("-", task_key.lower()).strip("-") or "task"
    revert_branch = f"revert/{key_slug}-{short_id}"

    # Revert in reverse merge order so dependents unwind cleanly.
    forward_order = [a for a in profile.cross_repo.merge_order if a in commits_map] + [
        a for a in sorted(commits_map) if a not in profile.cross_repo.merge_order
    ]
    order = list(reversed(forward_order))
    reverted_commits: dict[str, str] = {}
    revert_pr_urls: dict[str, str] = {}
    errors: list[str] = []

    for alias in order:
        repo_cfg = profile.repos.get(alias)
        orig_sha = str(commits_map.get(alias) or "").strip()
        if repo_cfg is None or not orig_sha:
            continue
        repo_root = repo_cfg.path.expanduser().resolve()
        if not repo_root.is_dir():
            errors.append(f"{alias}: local repository path missing")
            continue
        wt_dir = Path(tempfile.mkdtemp(prefix="autofixer-revert-"))
        try:
            remote = repo_cfg.delivery.remote or "origin"
            try:
                git_run(repo_root, "fetch", "--quiet", remote, timeout=60)
            except Exception:
                pass
            base_ref = resolve_base_ref(repo_cfg.base, repo_root)
            git_run(repo_root, "worktree", "add", "--detach", str(wt_dir), base_ref)
            git_run(wt_dir, "checkout", "-B", revert_branch)
            reverted_ok = False
            try:
                parents_raw = git_run(wt_dir, "rev-list", "--parents", "-n", "1", orig_sha)
                parents_txt = (
                    parents_raw.decode("utf-8", errors="replace") if isinstance(parents_raw, bytes) else str(parents_raw)
                ).strip()
                revert_args = ["revert", "--no-edit"]
                if len(parents_txt.split()) > 2:
                    revert_args.extend(["-m", "1"])
                revert_args.append(orig_sha)
                git_run(
                    wt_dir,
                    "-c",
                    "user.name=Autofixer",
                    "-c",
                    "user.email=autofixer@local",
                    *revert_args,
                )
                reverted_ok = True
            except Exception as rev_exc:
                try:
                    git_run(wt_dir, "revert", "--abort")
                except Exception:
                    pass
                # Fallback for squash-merged PRs: reverse-apply stored unified diff if available.
                diff_text = str(run.get("diff_text") or "")
                if diff_text.strip():
                    patch_file = wt_dir / ".autofixer-revert.patch"
                    try:
                        # Filter unified diff chunks belonging to this repo when multi-repo prefixed.
                        patch_file.write_text(diff_text, encoding="utf-8")
                        git_run(wt_dir, "apply", "-R", "--3way", str(patch_file))
                        patch_file.unlink(missing_ok=True)
                        git_run(wt_dir, "add", "-A")
                        git_run(
                            wt_dir,
                            "-c",
                            "user.name=Autofixer",
                            "-c",
                            "user.email=autofixer@local",
                            "commit",
                            "-m",
                            f"Revert {task_key} ({orig_sha[:8]})",
                        )
                        reverted_ok = True
                    except Exception:
                        patch_file.unlink(missing_ok=True)
                        raise rev_exc from None
                else:
                    raise rev_exc from None
            if not reverted_ok:
                raise RuntimeError("revert produced no commit")
            rev_raw = git_run(wt_dir, "rev-parse", "HEAD")
            rev_sha = (rev_raw.decode("utf-8", errors="replace") if isinstance(rev_raw, bytes) else str(rev_raw)).strip()
            reverted_commits[alias] = rev_sha
            if push_remote and repo_cfg.delivery.mode == "draft_pr" and repo_cfg.delivery.provider:
                push_branch_for_pr(repo_cfg, revert_branch)
        except Exception as exc:
            errors.append(f"{alias}: {redact_text(str(exc))[:220]}")
        finally:
            try:
                git_run(repo_root, "worktree", "remove", "--force", str(wt_dir))
            except Exception:
                shutil.rmtree(wt_dir, ignore_errors=True)

    if hosting_factory is not None and reverted_commits:
        pr_title = f"[REVERT] [{task_key}] Auto-revert after post-merge regression"
        pr_body = (
            f"Automatic revert of `{task_key}` (run `{run_id[:8]}`) triggered by post-merge production check.\n\n"
            f"Reason: {redact_text(reason or 'post-merge verification failed')[:400]}"
        )
        for alias in order:
            if alias not in reverted_commits:
                continue
            repo_cfg = profile.repos.get(alias)
            if repo_cfg is None or repo_cfg.delivery.mode != "draft_pr" or not repo_cfg.delivery.provider:
                continue
            try:
                provider = hosting_factory(repo_cfg.delivery.provider)
                url = provider.open_draft_pr(
                    repo_cfg=repo_cfg,
                    branch=revert_branch,
                    title=pr_title,
                    body=pr_body,
                    sibling_prs=revert_pr_urls or None,
                    merge_order=tuple(order),
                )
                revert_pr_urls[alias] = url
            except Exception as exc:
                errors.append(f"{alias} PR: {redact_text(str(exc))[:220]}")

    return {
        "ok": bool(reverted_commits) and not errors,
        "branch": revert_branch,
        "commits": reverted_commits,
        "pr_urls": revert_pr_urls,
        "errors": errors,
    }


def close_superseded_prs_for_task(
    *,
    store: Any,
    journal: Any | None,
    profile: ProjectProfile,
    task_key: str,
    keep_pr_urls: set[str],
    hosting_factory: Callable[[str], Any] | None,
    reason: str = "superseded by newer PR",
    apply: bool = True,
    active_run_id: str = "",
) -> list[dict[str, Any]]:
    """Close/decline open PRs from strictly older non-merged runs of the same task once superseded."""
    if hosting_factory is None or not hasattr(store, "list_runs_for_task"):
        return []
    from uuid import uuid4
    from .hosting.base import parse_pr_number

    runs = store.list_runs_for_task(profile.id, task_key, limit=25)
    # Runs are ordered newest-first; if active_run_id is provided, never close runs newer than it!
    if active_run_id:
        idx_active = next((i for i, r in enumerate(runs) if str(r.get("run_id") or "") == active_run_id), -1)
        if idx_active >= 0:
            runs = runs[idx_active + 1 :]
    closed_entries: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for old_run in runs:
        old_status = str(old_run.get("status") or "").lower()
        if old_status == "merged":
            continue
        raw_prs = old_run.get("pr_urls")
        if not isinstance(raw_prs, dict) or not raw_prs:
            continue
        old_rid = str(old_run.get("run_id") or "")
        for alias, raw_url in sorted(raw_prs.items()):
            pr_url = str(raw_url or "").strip()
            if not pr_url or pr_url in keep_pr_urls or pr_url in seen_urls:
                continue
            seen_urls.add(pr_url)
            repo_cfg = profile.repos.get(str(alias))
            if repo_cfg is None or repo_cfg.delivery.mode != "draft_pr" or not repo_cfg.delivery.provider:
                continue
            try:
                pr_num = parse_pr_number(pr_url)
            except ValueError:
                continue
            flag_key = f"supervisor:pr_closed:{profile.id}:{alias}:{pr_num}"
            if hasattr(store, "get_flag") and store.get_flag(flag_key) is not None:
                continue
            if not apply:
                closed_entries.append(
                    {
                        "project_id": profile.id,
                        "task_key": task_key,
                        "run_id": old_rid,
                        "repo": str(alias),
                        "pr_url": pr_url,
                        "status": "due",
                    }
                )
                continue
            try:
                provider = hosting_factory(repo_cfg.delivery.provider)
                if not hasattr(provider, "close_pr"):
                    continue
                res = provider.close_pr(repo_cfg=repo_cfg, pr_url=pr_url, reason=reason)
                if hasattr(store, "set_flag"):
                    store.set_flag(flag_key, "1")
                did_close = bool(isinstance(res, dict) and res.get("closed"))
                if did_close:
                    if journal is not None:
                        journal.emit(
                            str(uuid4()),
                            "pr_closed",
                            "confirmed",
                            {
                                "repo": str(alias),
                                "pr_url": pr_url,
                                "reason": redact_text(reason)[:240],
                                "state": str(res.get("state") or "closed"),
                            },
                            project_id=profile.id,
                            run_id=old_rid,
                            task_key=task_key,
                            task_version=int(old_run.get("task_version") or 1),
                        )
                    closed_entries.append(
                        {
                            "project_id": profile.id,
                            "task_key": task_key,
                            "run_id": old_rid,
                            "repo": str(alias),
                            "pr_url": pr_url,
                            "status": "closed",
                        }
                    )
            except Exception as exc:
                closed_entries.append(
                    {
                        "project_id": profile.id,
                        "task_key": task_key,
                        "run_id": old_rid,
                        "repo": str(alias),
                        "pr_url": pr_url,
                        "status": "error",
                        "error": redact_text(str(exc))[:200],
                    }
                )
    return closed_entries
