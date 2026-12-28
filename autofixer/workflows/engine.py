"""Streamlined workflow engine: work -> verify -> fix -> review -> publish -> auto_merge."""
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
import subprocess
import time
from typing import Any, Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..core.budgets import BudgetExceeded, BudgetManager, KillSwitchActive
from ..core.models import (
    ComplexityTier,
    PatchSet,
    ProjectProfile,
    Task,
    WorkType,
)
from ..core.receipts import ReceiptStore, task_fingerprint
from ..core.summary import build_published_summary, condense_human_text
from ..llm.providers import RejectedReply
from ..llm.router import ModelRouter
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from ..runners.base import VerificationRunner
from ..vcs.hosting.base import push_branch_for_pr
from ..vcs.merge import evaluate_auto_merge_eligibility, execute_run_merge_chain
from ..vcs.patch import validate_edit_path
from ..vcs.publish import (
    ConflictResolutionSeed,
    PublishResult,
    build_conflict_resolution_seed,
    check_patch_merge_conflicts,
    has_conflict_markers,
    publish_merge_resolution,
    publish_multi_repo,
)
from ..vcs.workspace import MultiRepoWorkspace, open_multi_repo_workspace
from .reviewer import IndependentReviewer
from .stages import (
    MissingMcpCapabilitiesError,
    PartialAgenticEditError,
    StageController,
    format_shell_policy_feedback,
    is_shell_or_tool_policy_rejection,
)


@dataclass(frozen=True)
class WorkflowOutcome:
    run_id: str
    status: str
    summary: str
    attempts: int = 0
    branch: str = ""
    commits: dict[str, str] = field(default_factory=dict)
    pr_urls: dict[str, str] = field(default_factory=dict)
    approval_id: str = ""
    tokens_used: int = 0
    cost_usd: float = 0.0

    @property
    def success(self) -> bool:
        return self.status in ("published", "merged", "completed")


class WorkflowEngine:
    """Executes the single-path autonomous workflow with isolation, budgets, verification, review, publish, and auto-merge."""

    def __init__(
        self,
        *,
        router: ModelRouter,
        runner: VerificationRunner,
        store: StateStore,
        journal: EventJournal,
        budgets: BudgetManager,
        hosting_factory: Callable[[str], Any] | None = None,
        self_repair_guard: Any | None = None,
        merge_post_hook: Callable[[str, str, dict[str, str], str], dict[str, Any]] | None = None,
    ):
        self.router = router
        self.runner = runner
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.stages = StageController(router)
        self.reviewer = IndependentReviewer(router)
        self.hosting_factory = hosting_factory
        self.self_repair_guard = self_repair_guard
        self.merge_post_hook = merge_post_hook

    def execute(
        self,
        profile: ProjectProfile,
        task: Task,
        *,
        work_type: WorkType = "bug",
        complexity: ComplexityTier = "low",
        receipt_store: ReceiptStore | None = None,
        can_publish: Callable[[], bool] | None = None,
        is_backlog: bool = False,
        tracker: Any | None = None,
    ) -> WorkflowOutcome:
        del tracker
        base_run_id = str(uuid5(NAMESPACE_URL, f"autofixer/{profile.id}/{task.board_id}/{task.key}/{task.version}"))
        existing_run = self.store.get_run(base_run_id)
        run_id = str(uuid4()) if existing_run is not None else base_run_id
        exec_t0 = time.monotonic()
        try:
            return self._execute_run(
                run_id=run_id,
                profile=profile,
                task=task,
                work_type=work_type,
                complexity=complexity,
                receipt_store=receipt_store,
                can_publish=can_publish,
                is_backlog=is_backlog,
            )
        finally:
            elapsed = max(0.0, time.monotonic() - exec_t0)
            ledger_tokens, ledger_cost = self.store.get_run_usage(run_id)
            self.store.finalize_run_metrics(
                run_id,
                duration_seconds_delta=elapsed,
                tokens_used=ledger_tokens,
                cost_usd=ledger_cost,
            )

    def _prepare_ticket_context(self, profile: ProjectProfile, task: Task) -> Task:
        """Merge verbatim operator notes into ticket comments."""
        operator_notes = [
            f"[Operator note]: {m['content']}"
            for m in self.store.list_dialog_messages(profile.id, task.key, limit=20)
            if m.get("role") == "operator" and m.get("mode") in ("note", "note_and_requeue") and m.get("content")
        ]
        existing_comments = tuple(str(c) for c in task.comments)
        merged_comments = existing_comments + tuple(
            note for note in operator_notes[-10:] if note not in existing_comments
        )
        return replace(task, comments=merged_comments)

    def _load_saved_checkpoint(self, profile: ProjectProfile, task_key: str) -> PatchSet | None:
        if not hasattr(self.store, "load_patch_checkpoint"):
            return None
        saved = self.store.load_patch_checkpoint(profile.id, task_key)
        if not saved:
            return None
        valid_files: dict[str, dict[str, str]] = {}
        for alias, rel_map in saved.items():
            repo_cfg = profile.repos.get(alias)
            if repo_cfg is None:
                continue
            for rel, content in rel_map.items():
                try:
                    validate_edit_path(repo_cfg, rel)
                    valid_files.setdefault(alias, {})[rel] = content
                except ValueError:
                    continue
        if not valid_files:
            return None
        return PatchSet(files_by_repo=valid_files)

    def _persist_checkpoint(self, profile: ProjectProfile, task_key: str, patch: PatchSet | None) -> None:
        if patch is not None and patch.files_by_repo and hasattr(self.store, "save_patch_checkpoint"):
            self.store.save_patch_checkpoint(profile.id, task_key, patch.files_by_repo)

    def _clear_checkpoint(self, profile: ProjectProfile, task_key: str) -> None:
        if hasattr(self.store, "clear_patch_checkpoint"):
            self.store.clear_patch_checkpoint(profile.id, task_key)

    def _maybe_auto_merge(
        self,
        *,
        profile: ProjectProfile,
        task: Task,
        run_id: str,
        work_type: WorkType,
        complexity: ComplexityTier,
        patch: PatchSet,
        branch: str,
        commits: dict[str, str],
        pr_urls: dict[str, str],
        summary: str,
        attempt: int,
        total_tokens: int,
        total_cost: float,
        is_backlog: bool,
    ) -> WorkflowOutcome:
        """Persist published state and autonomously merge PRs when profile policy and all gates allow."""
        self.store.upsert_run(
            run_id=run_id,
            project_id=profile.id,
            board_id=task.board_id,
            task_key=task.key,
            task_version=task.version,
            work_type=work_type,
            complexity=complexity,
            status="published",
            branch=branch,
            repos=commits,
            pr_urls=pr_urls,
            diff_text=patch.unified_diff,
            summary=summary,
            tokens_used=total_tokens,
            cost_usd=total_cost,
            is_backlog=is_backlog,
        )
        decision = evaluate_auto_merge_eligibility(
            profile,
            patch=patch,
            work_type=work_type,
            verify_passed=True,
            review_approved=True,
            pr_urls=pr_urls,
        )
        if not decision.eligible or self.hosting_factory is None:
            if profile.autonomy.auto_merge != "off" and pr_urls:
                self.journal.emit(
                    run_id,
                    "auto_merge",
                    "info",
                    {"eligible": False, "reason": decision.reason, "matched_paths": list(decision.matched_paths)},
                    project_id=profile.id,
                    run_id=run_id,
                    task_key=task.key,
                    task_version=task.version,
                    attempt=attempt,
                )
            return WorkflowOutcome(
                run_id=run_id,
                status="published",
                summary=summary,
                attempts=attempt,
                branch=branch,
                commits=commits,
                pr_urls=pr_urls,
                tokens_used=total_tokens,
                cost_usd=total_cost,
            )

        chain = execute_run_merge_chain(
            profile,
            pr_urls=pr_urls,
            branch=branch,
            hosting_factory=self.hosting_factory,
        )
        if not chain["merged"]:
            self.journal.emit(
                run_id,
                "auto_merge",
                "rejected",
                {"blockers": chain["blockers"], "results": chain["results"]},
                project_id=profile.id,
                run_id=run_id,
                task_key=task.key,
                task_version=task.version,
                attempt=attempt,
            )
            return WorkflowOutcome(
                run_id=run_id,
                status="published",
                summary=summary,
                attempts=attempt,
                branch=branch,
                commits=commits,
                pr_urls=pr_urls,
                tokens_used=total_tokens,
                cost_usd=total_cost,
            )

        merged_summary = f"[Автосмерджено] {summary}"
        self.store.upsert_run(
            run_id=run_id,
            project_id=profile.id,
            board_id=task.board_id,
            task_key=task.key,
            task_version=task.version,
            work_type=work_type,
            complexity=complexity,
            status="merged",
            branch=branch,
            repos=commits,
            pr_urls=pr_urls,
            diff_text=patch.unified_diff,
            summary=merged_summary,
            tokens_used=total_tokens,
            cost_usd=total_cost,
            is_backlog=is_backlog,
        )
        post_merge: dict[str, Any] = {}
        if self.merge_post_hook is not None:
            try:
                post_merge = self.merge_post_hook(profile.id, task.key, pr_urls, "autofixer:auto_merge")
            except Exception as exc:
                post_merge = {"error": str(exc)[:200]}
        self.journal.emit(
            str(uuid4()),
            "pr_merged",
            "confirmed",
            {
                "actor": "autofixer:auto_merge",
                "auto_merge": profile.autonomy.auto_merge,
                "order": chain["order"],
                "results": chain["results"],
                **({"post_merge": post_merge} if post_merge else {}),
            },
            project_id=profile.id,
            run_id=run_id,
            task_key=task.key,
            task_version=task.version,
            attempt=attempt,
        )
        return WorkflowOutcome(
            run_id=run_id,
            status="merged",
            summary=merged_summary,
            attempts=attempt,
            branch=branch,
            commits=commits,
            pr_urls=pr_urls,
            tokens_used=total_tokens,
            cost_usd=total_cost,
        )

    def _pause_mcp_gap(
        self,
        *,
        profile: ProjectProfile,
        task: Task,
        run_id: str,
        work_type: WorkType,
        complexity: ComplexityTier,
        exc: MissingMcpCapabilitiesError,
        attempt: int,
        total_tokens: int,
        total_cost: float,
        is_backlog: bool,
    ) -> WorkflowOutcome:
        approval_id = str(uuid5(NAMESPACE_URL, f"approval/{run_id}/mcp_capability_needed"))
        caps = ", ".join(exc.capabilities)
        summary = f"Missing read-only MCP capabilities: {caps}"
        if exc.summary:
            summary = f"{summary}. {exc.summary}"
        self.store.create_approval(
            approval_id,
            run_id,
            profile.id,
            "mcp_capability_needed",
            {
                "task_key": task.key,
                "task_title": task.title,
                "missing_mcp_capabilities": list(exc.capabilities),
                "summary": exc.summary,
                "model": exc.model,
            },
        )
        self.journal.emit(
            run_id,
            "mcp_gap",
            "paused",
            {"approval_id": approval_id, "missing_mcp_capabilities": list(exc.capabilities), "model": exc.model},
            project_id=profile.id,
            run_id=run_id,
            task_key=task.key,
            task_version=task.version,
            attempt=attempt,
        )
        self.store.upsert_run(
            run_id=run_id,
            project_id=profile.id,
            board_id=task.board_id,
            task_key=task.key,
            task_version=task.version,
            work_type=work_type,
            complexity=complexity,
            status="awaiting_approval",
            summary=summary,
            tokens_used=total_tokens,
            cost_usd=total_cost,
            is_backlog=is_backlog,
        )
        return WorkflowOutcome(
            run_id=run_id,
            status="awaiting_approval",
            summary=summary,
            attempts=attempt,
            approval_id=approval_id,
            tokens_used=total_tokens,
            cost_usd=total_cost,
        )

    def _run_conflict_resolution(
        self,
        *,
        profile: ProjectProfile,
        ws: MultiRepoWorkspace,
        task: Task,
        run_id: str,
        work_type: WorkType,
        complexity: ComplexityTier,
        prior_run: dict[str, Any],
        can_publish: Callable[[], bool] | None,
        is_backlog: bool,
    ) -> WorkflowOutcome | None:
        """Resolve merge conflicts in place on an existing PR branch without creating duplicate PRs."""
        prior_branch = str(prior_run.get("branch") or "").strip()
        prior_pr_urls = dict(prior_run.get("pr_urls")) if isinstance(prior_run.get("pr_urls"), dict) else {}
        prior_repos = dict(prior_run.get("repos")) if isinstance(prior_run.get("repos"), dict) else {}
        seed_aliases = sorted(a for a in (set(prior_repos) | set(prior_pr_urls)) if a in profile.repos)
        conflict_seeds: dict[str, ConflictResolutionSeed] = {}
        for alias in seed_aliases:
            try:
                seed = build_conflict_resolution_seed(
                    profile.repos[alias],
                    prior_branch,
                    target_sha=ws.bases[alias],
                )
            except (ValueError, OSError):
                return None
            if seed is not None:
                conflict_seeds[alias] = seed
        if not conflict_seeds:
            return None

        seed_overlay: dict[str, dict[str, str]] = {
            alias: dict(seed.merged_files) for alias, seed in conflict_seeds.items()
        }
        old_commits = {alias: seed.old_branch_sha for alias, seed in conflict_seeds.items()}
        conflict_context: dict[str, Any] = {
            "existing_branch": prior_branch,
            "existing_pr_urls": prior_pr_urls,
            "conflicting_files": {
                alias: list(seed.conflicting_files) for alias, seed in sorted(conflict_seeds.items())
            },
            "clean_files": {
                alias: list(seed.clean_files) for alias, seed in sorted(conflict_seeds.items())
            },
            "original_branch_diffs": {
                alias: {rel: diff for rel, diff in sorted(seed.branch_diff_by_file.items())}
                for alias, seed in sorted(conflict_seeds.items())
            },
        }
        conflict_history: list[dict[str, Any]] = []
        conflict_patch: PatchSet | None = None
        total_tokens = 0
        total_cost = 0.0
        max_attempts = profile.models.max_attempts

        for attempt in range(1, max_attempts + 1):
            self.budgets.check_allowed(profile.id, profile.budgets, run_id=run_id)
            active_overlay = conflict_patch.files_by_repo if conflict_patch is not None else seed_overlay
            edit_ok = False
            for inline_try in range(2):
                try:
                    patch, tok_c, cost_c, model_used, agent_meta = self.stages.run_agentic_edit(
                        profile=profile,
                        workspace=ws,
                        run_id=run_id,
                        task=task,
                        attempt=attempt,
                        history=conflict_history,
                        seed_overlay=active_overlay,
                        conflict_context=conflict_context,
                        timeout_s=900,
                    )
                    total_tokens += tok_c
                    total_cost += cost_c
                    marker_hits = [
                        f"{a}/{rel}"
                        for a, files in sorted(patch.files_by_repo.items())
                        for rel, content in sorted(files.items())
                        if has_conflict_markers(content)
                    ]
                    if marker_hits:
                        conflict_patch = patch
                        raise ValueError(f"unresolved Git conflict markers remain in: {', '.join(marker_hits)}")
                    edit_ok = True
                    break
                except PartialAgenticEditError as exc:
                    conflict_patch = exc.patch
                    err_s = str(exc)
                    conflict_history.append({"attempt": attempt, "stage": "conflict_resolve", "failure": err_s})
                    self.journal.emit(
                        run_id, "edit", "rejected", {"error": err_s, "mode": "conflict_resolution"},
                        project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                    )
                    break
                except (ValueError, OSError) as exc:
                    err_s = str(exc)
                    failure_msg = (
                        format_shell_policy_feedback(exc)
                        if is_shell_or_tool_policy_rejection(exc)
                        else err_s
                    )
                    conflict_history.append({"attempt": attempt, "stage": "conflict_resolve", "failure": failure_msg})
                    self.journal.emit(
                        run_id, "edit", "rejected",
                        {"error": err_s, "mode": "conflict_resolution", "inline_retry": inline_try == 0},
                        project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                    )
                    if inline_try == 0 and isinstance(exc, ValueError):
                        self.budgets.check_allowed(profile.id, profile.budgets, run_id=run_id)
                        if conflict_patch is not None:
                            active_overlay = conflict_patch.files_by_repo
                        continue
                    break
            if not edit_ok:
                continue

            changed_qpaths = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
            self.journal.emit(
                run_id, "edit", "confirmed",
                {"model": model_used, "mode": "conflict_resolution", "branch": prior_branch, "files": changed_qpaths},
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
            )
            verification = self.runner.verify(profile, ws.bases, patch)
            self.journal.emit(
                run_id, "verify", "confirmed" if verification.passed else "rejected",
                {"summary": verification.summary, "model": model_used, "mode": "conflict_resolution"},
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
            )
            if not verification.passed:
                conflict_patch = patch
                conflict_history.append({
                    "attempt": attempt,
                    "stage": "verify",
                    "failure": verification.summary,
                    "files_edited": changed_qpaths,
                })
                continue

            try:
                review = self.reviewer.review(
                    profile=profile,
                    run_id=run_id,
                    task=task,
                    patch=patch,
                    verification=verification,
                    workspace=ws,
                )
            except (OSError, ValueError, RejectedReply) as exc:
                err_msg = str(exc)
                conflict_patch = patch
                self.journal.emit(
                    run_id, "review", "rejected", {"model": "reviewer_failed", "error": err_msg},
                    project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                )
                conflict_history.append({"attempt": attempt, "stage": "review", "failure": err_msg, "files_edited": changed_qpaths})
                continue

            total_tokens += review.tokens
            total_cost += review.cost_usd
            self.journal.emit(
                run_id, "review", "confirmed" if review.approved else "rejected",
                {"model": review.model, "summary": review.summary, "findings": list(review.findings), "mode": "conflict_resolution"},
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
            )
            if not review.approved:
                conflict_patch = patch
                conflict_history.append({
                    "attempt": attempt,
                    "stage": "review",
                    "summary": review.summary,
                    "findings": list(review.findings),
                    "files_edited": changed_qpaths,
                })
                continue

            pre_conflicts = check_patch_merge_conflicts(profile, ws.bases, patch, fetch=True)
            if pre_conflicts:
                conflict_patch = patch
                conflict_desc = "; ".join(f"{a}: {', '.join(fs)}" for a, fs in sorted(pre_conflicts.items()))
                conflict_history.append({
                    "attempt": attempt,
                    "stage": "conflict",
                    "failure": f"Target branch advanced again during resolution: {conflict_desc}",
                })
                continue

            try:
                ws.verify(check_bases=True)
                pub_res = publish_merge_resolution(
                    profile,
                    prior_branch,
                    old_commits,
                    ws.bases,
                    patch,
                    can_publish=can_publish,
                    commit_summary=f"Autofixer: resolve merge conflict for {task.key} on {prior_branch}",
                )
            except ValueError as pub_exc:
                if "base branch drifted" not in str(pub_exc):
                    raise
                drift_msg = str(pub_exc)
                self.journal.emit(
                    run_id, "conflict", "rejected", {"reason": "base_drifted", "error": drift_msg},
                    project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                )
                drift_summary = f"Не удалось обновить ветку {prior_branch}: целевая ветка снова обновилась ({drift_msg}). Требуется повтор."
                self.store.upsert_run(
                    run_id=run_id, project_id=profile.id, board_id=task.board_id,
                    task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                    status="failed", summary=drift_summary, tokens_used=total_tokens, cost_usd=total_cost,
                    is_backlog=is_backlog,
                )
                return WorkflowOutcome(
                    run_id=run_id, status="failed", summary=drift_summary,
                    attempts=attempt, tokens_used=total_tokens, cost_usd=total_cost,
                )

            pr_push_errors: dict[str, str] = {}
            if self.hosting_factory is not None:
                for alias in sorted(pub_res.commits):
                    repo_cfg = profile.repos[alias]
                    if repo_cfg.delivery.mode == "draft_pr":
                        try:
                            push_branch_for_pr(repo_cfg, prior_branch)
                        except Exception as exc:
                            err_s = str(exc)
                            pr_push_errors[alias] = err_s
                            self.journal.emit(
                                run_id, "publish_pr", "rejected",
                                {"repo": alias, "branch": prior_branch, "error": err_s, "mode": "conflict_resolution"},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )

            merged_commits = dict(prior_repos)
            merged_commits.update(pub_res.commits)
            self.journal.emit(
                run_id, "publish", "confirmed",
                {
                    "branch": prior_branch,
                    "commits": merged_commits,
                    "pr_urls": prior_pr_urls,
                    "mode": "conflict_resolution",
                    "resolved_repos": sorted(pub_res.commits),
                    **({"pr_errors": pr_push_errors} if pr_push_errors else {}),
                },
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
            )
            resolved_desc = "; ".join(
                f"{a}: {', '.join(s.conflicting_files)}" for a, s in sorted(conflict_seeds.items())
            )
            fix_txt = str(agent_meta.get("summary") or review.summary or "").strip()
            summary = build_published_summary(
                task_title=task.title,
                cause=f"Конфликт слияния ветки {prior_branch} со свежей целевой веткой ({resolved_desc}).",
                fix_summary=fix_txt or f"Конфликт разрешён на месте в существующей ветке {prior_branch} без создания дублирующих PR.",
                review_summary=review.summary,
                branch=prior_branch,
                repo_count=len(merged_commits),
                file_count=len(changed_qpaths),
                pr_urls=prior_pr_urls,
            )
            if hasattr(self.store, "get_task_queue_control") and hasattr(self.store, "upsert_task_queue_control"):
                qctrl = self.store.get_task_queue_control(task.board_id, task.key)
                if qctrl and str(qctrl.get("updated_by") or "") == "supervisor:pr_conflict":
                    self.store.upsert_task_queue_control(
                        board_id=task.board_id,
                        task_key=task.key,
                        project_id=profile.id,
                        priority=0,
                        updated_by="worker:conflict_resolved",
                    )
            return self._maybe_auto_merge(
                profile=profile,
                task=task,
                run_id=run_id,
                work_type=work_type,
                complexity=complexity,
                patch=patch,
                branch=prior_branch,
                commits=merged_commits,
                pr_urls=prior_pr_urls,
                summary=summary,
                attempt=attempt,
                total_tokens=total_tokens,
                total_cost=total_cost,
                is_backlog=is_backlog,
            )
        return None

    def _execute_run(
        self,
        *,
        run_id: str,
        profile: ProjectProfile,
        task: Task,
        work_type: WorkType = "bug",
        complexity: ComplexityTier = "low",
        receipt_store: ReceiptStore | None = None,
        can_publish: Callable[[], bool] | None = None,
        is_backlog: bool = False,
    ) -> WorkflowOutcome:
        task = self._prepare_ticket_context(profile, task)
        self.store.upsert_run(
            run_id=run_id,
            project_id=profile.id,
            board_id=task.board_id,
            task_key=task.key,
            task_version=task.version,
            work_type=work_type,
            complexity=complexity,
            status="running",
            task_title=task.title,
            ticket_url=task.url,
            sprint_id=task.sprint_id,
            is_backlog=is_backlog,
        )

        if profile.mode == "self_repair" and self.self_repair_guard is not None:
            self.self_repair_guard.validate_profile(profile)

        if task.task_type in profile.backlog.skip_task_types:
            msg = f"Skipped task_type={task.task_type!r} per backlog.skip_task_types"
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status="skipped_type", summary=msg, is_backlog=is_backlog,
            )
            return WorkflowOutcome(run_id=run_id, status="skipped_type", summary=msg)

        if work_type in ("needs_info", "manual"):
            msg = f"Task classified as {work_type}; human action required"
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status="needs_human", summary=msg, is_backlog=is_backlog,
            )
            return WorkflowOutcome(run_id=run_id, status="needs_human", summary=f"Routed to {work_type}")

        total_tokens = 0
        total_cost = 0.0
        history: list[dict[str, Any]] = []
        prior_task_runs = self.store.list_runs_for_task(profile.id, task.key, limit=5)
        prior_conflict_candidate = next(
            (
                r
                for r in prior_task_runs
                if r.get("status") in ("pr_conflict", "published")
                and str(r.get("branch") or "").strip()
                and (isinstance(r.get("pr_urls"), dict) and r.get("pr_urls") or isinstance(r.get("repos"), dict) and r.get("repos"))
            ),
            None,
        )

        try:
            with self.budgets.acquire_slot(profile.id, profile.max_concurrency):
                with ExitStack() as ws_stack:
                    try:
                        ws = ws_stack.enter_context(open_multi_repo_workspace(profile, task.key, task.version))
                    except (ValueError, subprocess.SubprocessError, OSError) as exc:
                        err_msg = f"Workspace setup failed: {exc}"
                        self.journal.emit(
                            run_id, "workspace", "failed", {"error": err_msg},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version,
                        )
                        self.store.upsert_run(
                            run_id=run_id, project_id=profile.id, board_id=task.board_id,
                            task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                            status="failed", summary=err_msg, tokens_used=total_tokens, cost_usd=total_cost,
                            is_backlog=is_backlog,
                        )
                        return WorkflowOutcome(
                            run_id=run_id, status="failed", summary=err_msg,
                            tokens_used=total_tokens, cost_usd=total_cost,
                        )

                    if prior_conflict_candidate is not None:
                        resolved = self._run_conflict_resolution(
                            profile=profile,
                            ws=ws,
                            task=task,
                            run_id=run_id,
                            work_type=work_type,
                            complexity=complexity,
                            prior_run=prior_conflict_candidate,
                            can_publish=can_publish,
                            is_backlog=is_backlog,
                        )
                        if resolved is not None:
                            return resolved

                    max_attempts = profile.models.max_attempts
                    last_patch: PatchSet | None = self._load_saved_checkpoint(profile, task.key)

                    for attempt in range(1, max_attempts + 1):
                        self.budgets.check_allowed(profile.id, profile.budgets, run_id=run_id)
                        try:
                            patch, tok_c, cost_c, model_used, agent_meta = self.stages.run_agentic_edit(
                                profile=profile,
                                workspace=ws,
                                run_id=run_id,
                                task=task,
                                attempt=attempt,
                                history=history,
                                seed_overlay=last_patch.files_by_repo if last_patch is not None else None,
                            )
                            total_tokens += tok_c
                            total_cost += cost_c
                        except PartialAgenticEditError as exc:
                            last_patch = exc.patch
                            self._persist_checkpoint(profile, task.key, exc.patch)
                            partial_files = sorted(f"{r}/{p}" for r, m in exc.patch.files_by_repo.items() for p in m)
                            history.append({
                                "attempt": attempt,
                                "stage": "edit",
                                "failure": str(exc),
                                "partial_files_preserved": partial_files,
                            })
                            self.journal.emit(
                                run_id, "edit", "rejected",
                                {"error": str(exc), "partial_files_preserved": partial_files},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            continue
                        except MissingMcpCapabilitiesError as exc:
                            total_tokens += exc.tokens
                            total_cost += exc.cost_usd
                            return self._pause_mcp_gap(
                                profile=profile,
                                task=task,
                                run_id=run_id,
                                work_type=work_type,
                                complexity=complexity,
                                exc=exc,
                                attempt=attempt,
                                total_tokens=total_tokens,
                                total_cost=total_cost,
                                is_backlog=is_backlog,
                            )
                        except (ValueError, OSError) as exc:
                            err_s = str(exc)
                            failure_msg = (
                                format_shell_policy_feedback(exc)
                                if is_shell_or_tool_policy_rejection(exc)
                                else err_s
                            )
                            history.append({"attempt": attempt, "stage": "edit", "failure": failure_msg})
                            self.journal.emit(
                                run_id, "edit", "rejected", {"error": err_s},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            continue

                        changed_qpaths = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                        self._persist_checkpoint(profile, task.key, patch)
                        self.journal.emit(
                            run_id, "edit", "confirmed",
                            {
                                "model": model_used,
                                "cause": str(agent_meta.get("cause", "")),
                                "files": changed_qpaths,
                                "missing_mcp_capabilities": list(agent_meta.get("missing_mcp_capabilities", [])),
                            },
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )

                        if profile.mode == "self_repair" and self.self_repair_guard is not None:
                            self.self_repair_guard.validate_patch(profile, patch)

                        verification = self.runner.verify(profile, ws.bases, patch)
                        self.journal.emit(
                            run_id, "verify", "confirmed" if verification.passed else "rejected",
                            {"summary": verification.summary, "model": model_used},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )
                        if work_type == "bug" and not verification.passed and (not verification.repro_failed_before) and verification.repro_passed_after:
                            summary = f"Bug not reproducible on base HEAD: {verification.summary}"
                            self.store.upsert_run(
                                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                task_key=task.key, task_version=task.version, work_type=work_type,
                                complexity=complexity, status="not_reproducible", summary=summary,
                                tokens_used=total_tokens, cost_usd=total_cost, is_backlog=is_backlog,
                            )
                            return WorkflowOutcome(
                                run_id=run_id, status="not_reproducible", summary=summary,
                                attempts=attempt, tokens_used=total_tokens, cost_usd=total_cost,
                            )
                        if not verification.passed:
                            last_patch = patch
                            history.append({
                                "attempt": attempt,
                                "stage": "verify",
                                "failure": verification.summary,
                                "files_edited": changed_qpaths,
                            })
                            continue

                        try:
                            review = self.reviewer.review(
                                profile=profile,
                                run_id=run_id,
                                task=task,
                                patch=patch,
                                verification=verification,
                                workspace=ws,
                            )
                        except (OSError, ValueError, RejectedReply) as exc:
                            err_msg = str(exc)
                            last_patch = patch
                            self.journal.emit(
                                run_id, "review", "rejected", {"model": "reviewer_failed", "error": err_msg},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            history.append({
                                "attempt": attempt,
                                "stage": "review",
                                "failure": err_msg,
                                "files_edited": changed_qpaths,
                            })
                            continue

                        total_tokens += review.tokens
                        total_cost += review.cost_usd
                        self.journal.emit(
                            run_id, "review", "confirmed" if review.approved else "rejected",
                            {"model": review.model, "summary": review.summary, "findings": list(review.findings)},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )
                        if not review.approved:
                            last_patch = patch
                            history.append({
                                "attempt": attempt,
                                "stage": "review",
                                "summary": review.summary,
                                "findings": list(review.findings),
                                "files_edited": changed_qpaths,
                            })
                            continue

                        pre_conflicts = check_patch_merge_conflicts(profile, ws.bases, patch, fetch=True)
                        if pre_conflicts:
                            conflict_desc = "; ".join(
                                f"{alias}: {', '.join(files)}" for alias, files in sorted(pre_conflicts.items())
                            )
                            history.append({
                                "attempt": attempt,
                                "stage": "conflict",
                                "failure": f"Merge conflict with updated target branch: {conflict_desc}",
                                "conflicting_files": {k: list(v) for k, v in pre_conflicts.items()},
                            })
                            self.journal.emit(
                                run_id, "conflict", "rejected",
                                {"conflicts": {k: list(v) for k, v in pre_conflicts.items()}},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            continue

                        try:
                            ws.verify(check_bases=True)
                            pub: PublishResult = publish_multi_repo(
                                profile,
                                ws.bases,
                                patch,
                                task.key,
                                task.version,
                                receipt_store=receipt_store,
                                receipt_context={
                                    "run_id": run_id,
                                    "board_id": task.board_id,
                                    "fingerprint": task_fingerprint(task.title, task.description, task.labels, task.assignee),
                                },
                                can_publish=can_publish,
                            )
                        except ValueError as pub_exc:
                            if "base branch drifted" not in str(pub_exc):
                                raise
                            drift_msg = str(pub_exc)
                            self.journal.emit(
                                run_id, "conflict", "rejected", {"reason": "base_drifted", "error": drift_msg},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            drift_summary = f"Не удалось опубликовать патч: базовая ветка обновилась во время работы ({drift_msg}). Требуется перезапуск на свежей базе."
                            self.store.upsert_run(
                                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                status="failed", summary=drift_summary, tokens_used=total_tokens, cost_usd=total_cost,
                                is_backlog=is_backlog,
                            )
                            return WorkflowOutcome(
                                run_id=run_id, status="failed", summary=drift_summary,
                                attempts=attempt, tokens_used=total_tokens, cost_usd=total_cost,
                            )

                        pr_urls: dict[str, str] = {}
                        pr_errors: dict[str, str] = {}
                        if self.hosting_factory is not None:
                            ordered_aliases = [
                                a for a in profile.cross_repo.merge_order if a in pub.commits
                            ] + [a for a in sorted(pub.commits) if a not in profile.cross_repo.merge_order]
                            for alias in ordered_aliases:
                                deliv = profile.repos[alias].delivery
                                if deliv.mode == "draft_pr" and deliv.provider:
                                    try:
                                        provider = self.hosting_factory(deliv.provider)
                                        pr_urls[alias] = provider.open_draft_pr(
                                            repo_cfg=profile.repos[alias],
                                            branch=pub.branch,
                                            title=f"[{task.key}] {task.title}",
                                            body=f"Automated draft PR for {task.key}.\n\n{review.summary}",
                                            sibling_prs=dict(pr_urls),
                                            merge_order=profile.cross_repo.merge_order,
                                        )
                                    except Exception as exc:
                                        err_s = str(exc)[:240]
                                        pr_errors[alias] = err_s
                                        self.journal.emit(
                                            run_id, "publish_pr", "rejected",
                                            {"repo": alias, "branch": pub.branch, "error": err_s},
                                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                        )

                        self.journal.emit(
                            run_id, "publish", "confirmed",
                            {"branch": pub.branch, "commits": pub.commits, "pr_urls": pr_urls, **({"pr_errors": pr_errors} if pr_errors else {})},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )
                        cause_txt, tok_sc, cost_sc = condense_human_text(
                            str(agent_meta.get("cause", "")),
                            router=self.router,
                            profile=profile,
                            run_id=run_id,
                            purpose="root cause explanation",
                        )
                        total_tokens += tok_sc
                        total_cost += cost_sc
                        fix_txt, tok_sf, cost_sf = condense_human_text(
                            str(agent_meta.get("summary", "")) or review.summary,
                            router=self.router,
                            profile=profile,
                            run_id=run_id,
                            purpose="fix summary",
                        )
                        total_tokens += tok_sf
                        total_cost += cost_sf
                        changed_count = sum(len(m) for m in patch.files_by_repo.values())
                        summary = build_published_summary(
                            task_title=task.title,
                            cause=cause_txt,
                            fix_summary=fix_txt,
                            review_summary=review.summary,
                            branch=pub.branch,
                            repo_count=len(pub.commits),
                            file_count=changed_count,
                            pr_urls=pr_urls,
                        )
                        self._clear_checkpoint(profile, task.key)
                        return self._maybe_auto_merge(
                            profile=profile,
                            task=task,
                            run_id=run_id,
                            work_type=work_type,
                            complexity=complexity,
                            patch=patch,
                            branch=pub.branch,
                            commits=pub.commits,
                            pr_urls=pr_urls,
                            summary=summary,
                            attempt=attempt,
                            total_tokens=total_tokens,
                            total_cost=total_cost,
                            is_backlog=is_backlog,
                        )

            fail_summary = f"Failed after {max_attempts} attempt(s)"
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status="failed", summary=fail_summary, tokens_used=total_tokens, cost_usd=total_cost,
                is_backlog=is_backlog,
            )
            return WorkflowOutcome(
                run_id=run_id, status="failed", summary=fail_summary,
                attempts=max_attempts, tokens_used=total_tokens, cost_usd=total_cost,
            )
        except (BudgetExceeded, KillSwitchActive) as exc:
            status = "paused" if isinstance(exc, KillSwitchActive) else "budget_exhausted"
            self.journal.emit(
                run_id, "guardrail", "paused", {"reason": str(exc)},
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version,
            )
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status=status, summary=str(exc), tokens_used=total_tokens, cost_usd=total_cost,
                is_backlog=is_backlog,
            )
            return WorkflowOutcome(
                run_id=run_id, status=status, summary=str(exc),
                tokens_used=total_tokens, cost_usd=total_cost,
            )
