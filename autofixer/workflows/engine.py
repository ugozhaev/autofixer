"""Streamlined workflow engine: work -> verify -> fix -> review -> publish -> auto_merge."""
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
import inspect
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..core.budgets import BudgetExceeded, BudgetManager, KillSwitchActive
from ..core.models import ComplexityTier, PatchSet, ProjectProfile, Task, WorkType
from ..core.receipts import ReceiptStore, task_fingerprint
from ..core.resilience import (
    ErrorKind,
    classify_error,
    clear_backoff_flag,
    record_backoff_failure,
)
from ..core.security import redact_text
from ..core.summary import build_published_summary, format_short_error
from ..llm.executor import SessionPausedError
from ..llm.providers import RejectedReply
from ..llm.router import ModelRouter
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from ..runners.base import VerificationRunner
from ..vcs.hosting.base import push_branch_for_pr
from ..vcs.merge import (
    close_superseded_prs_for_task,
    evaluate_auto_merge_eligibility,
    execute_run_merge_chain,
    match_forbidden_topic,
)
from ..vcs.patch import collect_patch_from_dir, validate_edit_path
from ..vcs.publish import (
    ConflictResolutionSeed,
    build_conflict_resolution_seed,
    check_patch_merge_conflicts,
    has_conflict_markers,
    publish_merge_resolution,
    publish_multi_repo,
)
from ..vcs.workspace import MultiRepoWorkspace, git_run, open_multi_repo_workspace
from .hooks import match_ui_files, run_external_check_hook
from .reviewer import IndependentReviewer, MAX_REVIEWER_SESSION_TURNS
from .stages import (
    MAX_WORKER_SESSION_TURNS,
    PartialAgenticEditError,
    StageController,
    build_handoff_summary,
    cleanup_session_runtime_dirs,
    cleanup_task_workspace_dir,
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
    final_task: Task | None = None

    @property
    def success(self) -> bool:
        return self.status in ("published", "ready_to_merge", "merged", "done", "completed")


@dataclass(frozen=True)
class _ConflictPlan:
    branch: str
    prior_pr_urls: dict[str, str]
    prior_repos: dict[str, str]
    old_commits: dict[str, str]
    seeds: dict[str, ConflictResolutionSeed]
    seed_overlay: dict[str, dict[str, str]]
    context: dict[str, Any]


class WorkflowEngine:
    """Single-path autonomous workflow: edit -> verify -> review -> publish -> auto_merge."""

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
        sessions_dir: Path | None = None,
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
        if sessions_dir is not None:
            self.sessions_dir: Path | None = Path(sessions_dir)
            self.tasks_dir: Path | None = self.sessions_dir.parent / "tasks"
        elif hasattr(store, "db_path"):
            self.sessions_dir = Path(store.db_path).parent / "sessions"
            self.tasks_dir = Path(store.db_path).parent / "tasks"
        else:
            self.sessions_dir = None
            self.tasks_dir = None

    def _task_dir_for(self, project_id: str, task_key: str) -> Path | None:
        if self.tasks_dir is None:
            return None
        safe_pid = "".join(c if (c.isalnum() or c in "-_") else "_" for c in project_id)[:48] or "proj"
        safe_tk = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in task_key)[:64] or "task"
        return self.tasks_dir / f"{safe_pid}__{safe_tk}"

    def _cleanup_ticket_context(self, project_id: str, task_key: str) -> None:
        stored_dir = ""
        if hasattr(self.store, "delete_task_context"):
            stored_dir = self.store.delete_task_context(project_id, task_key)
        cleanup_task_workspace_dir(stored_dir or self._task_dir_for(project_id, task_key))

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
        started_as_ready: bool | None = None,
    ) -> WorkflowOutcome:
        base_run_id = str(uuid5(NAMESPACE_URL, f"autofixer/{profile.id}/{task.board_id}/{task.key}/{task.version}"))
        run_id = str(uuid4()) if self.store.get_run(base_run_id) is not None else base_run_id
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
                tracker=tracker,
                started_as_ready=started_as_ready,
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

    def _finalize_live_session(
        self,
        run_id: str,
        session_dir: Path | None,
        *,
        status: str,
        preserve_workspace: bool = False,
    ) -> None:
        if hasattr(self.store, "get_live_session") and hasattr(self.store, "transition_live_session_status"):
            cur = self.store.get_live_session(run_id)
            if cur is not None and cur.get("status") not in ("paused", "closed", "completed"):
                self.store.transition_live_session_status(
                    run_id,
                    expected_statuses=("running", "pausing", "chatting", "resume_requested"),
                    new_status=status,
                )
        if not preserve_workspace:
            cleanup_session_runtime_dirs(session_dir)

    def resume_session(
        self,
        profile: ProjectProfile,
        task: Task,
        session: dict[str, Any],
        *,
        receipt_store: ReceiptStore | None = None,
        can_publish: Callable[[], bool] | None = None,
    ) -> WorkflowOutcome:
        """Resume a paused interactive worker session back into the autonomous workflow."""
        run_id = str(session["run_id"])
        work_type: WorkType = str(session.get("work_type") or "bug")  # type: ignore[assignment]
        complexity: ComplexityTier = str(session.get("complexity") or "low")  # type: ignore[assignment]
        is_backlog = bool(session.get("is_backlog"))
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
                resume_session=session,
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

    def _load_saved_checkpoint(
        self,
        profile: ProjectProfile,
        task_key: str,
        *,
        current_bases: dict[str, str] | None = None,
        fallback_bases: dict[str, str] | None = None,
    ) -> PatchSet | None:
        if not hasattr(self.store, "load_patch_checkpoint"):
            return None
        saved = self.store.load_patch_checkpoint(profile.id, task_key)
        if not saved:
            return None
        if current_bases:
            cp_bases: dict[str, str] = {}
            if hasattr(self.store, "get_flag"):
                raw_b = self.store.get_flag(f"checkpoint_bases:{profile.id}:{task_key}")
                if raw_b:
                    try:
                        parsed_b = json.loads(raw_b)
                        if isinstance(parsed_b, dict):
                            cp_bases = {str(k): str(v) for k, v in parsed_b.items() if str(v)}
                    except Exception:
                        cp_bases = {}
            if not cp_bases and fallback_bases:
                cp_bases = {str(k): str(v) for k, v in fallback_bases.items() if str(v)}
            for alias in saved:
                cur_sha = current_bases.get(alias)
                if cur_sha and cp_bases.get(alias) != cur_sha:
                    # Base branch moved since this full-file checkpoint was saved: discard stale snapshot
                    # so we never revert merged commits from master (handoff_summary is still preserved).
                    self._clear_checkpoint(profile, task_key)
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
        return PatchSet(files_by_repo=valid_files) if valid_files else None

    def _persist_checkpoint(
        self,
        profile: ProjectProfile,
        task_key: str,
        patch: PatchSet | None,
        *,
        bases: dict[str, str] | None = None,
    ) -> None:
        if patch is not None and patch.files_by_repo and hasattr(self.store, "save_patch_checkpoint"):
            self.store.save_patch_checkpoint(profile.id, task_key, patch.files_by_repo)
            if bases and hasattr(self.store, "set_flag"):
                self.store.set_flag(
                    f"checkpoint_bases:{profile.id}:{task_key}",
                    json.dumps(bases, ensure_ascii=False, sort_keys=True),
                )

    def _clear_checkpoint(self, profile: ProjectProfile, task_key: str) -> None:
        if hasattr(self.store, "clear_patch_checkpoint"):
            self.store.clear_patch_checkpoint(profile.id, task_key)
        if hasattr(self.store, "delete_flag"):
            self.store.delete_flag(f"checkpoint_bases:{profile.id}:{task_key}")

    def _build_conflict_plan(
        self,
        profile: ProjectProfile,
        ws: MultiRepoWorkspace,
        task_key: str,
    ) -> _ConflictPlan | None:
        prior_runs = self.store.list_runs_for_task(profile.id, task_key, limit=5)
        prior = next(
            (
                r
                for r in prior_runs
                if r.get("status") in ("pr_conflict", "published")
                and str(r.get("branch") or "").strip()
                and (
                    (isinstance(r.get("pr_urls"), dict) and r.get("pr_urls"))
                    or (isinstance(r.get("repos"), dict) and r.get("repos"))
                )
            ),
            None,
        )
        if prior is None:
            return None
        prior_branch = str(prior.get("branch") or "").strip()
        raw_prior_prs = prior.get("pr_urls")
        raw_prior_repos = prior.get("repos")
        prior_pr_urls = dict(raw_prior_prs) if isinstance(raw_prior_prs, dict) else {}
        prior_repos = dict(raw_prior_repos) if isinstance(raw_prior_repos, dict) else {}
        seed_aliases = sorted(a for a in (set(prior_repos) | set(prior_pr_urls)) if a in profile.repos)
        seeds: dict[str, ConflictResolutionSeed] = {}
        for alias in seed_aliases:
            try:
                seed = build_conflict_resolution_seed(profile.repos[alias], prior_branch, target_sha=ws.bases[alias])
            except (ValueError, OSError):
                return None
            if seed is not None:
                seeds[alias] = seed
        if not seeds:
            return None
        old_commits: dict[str, str] = {}
        for alias in seed_aliases:
            if alias in seeds:
                old_commits[alias] = seeds[alias].old_branch_sha
                continue
            prior_sha = ""
            try:
                prior_sha = git_run(
                    profile.repos[alias].path.resolve(),
                    "rev-parse",
                    "--verify",
                    f"refs/heads/{prior_branch}",
                    timeout=10,
                ).decode("utf-8").strip()
            except (OSError, subprocess.SubprocessError):
                prior_sha = str(prior_repos.get(alias) or "").strip()
            if prior_sha:
                old_commits[alias] = prior_sha
        return _ConflictPlan(
            branch=prior_branch,
            prior_pr_urls=prior_pr_urls,
            prior_repos=prior_repos,
            old_commits=old_commits,
            seeds=seeds,
            seed_overlay={a: dict(s.merged_files) for a, s in seeds.items()},
            context={
                "existing_branch": prior_branch,
                "existing_pr_urls": prior_pr_urls,
                "conflicting_files": {a: list(s.conflicting_files) for a, s in sorted(seeds.items())},
                "clean_files": {a: list(s.clean_files) for a, s in sorted(seeds.items())},
                "original_branch_diffs": {
                    a: {rel: diff for rel, diff in sorted(s.branch_diff_by_file.items())}
                    for a, s in sorted(seeds.items())
                },
            },
        )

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
        circuit_breaker_tripped = bool(self.store.get_flag(f"auto_merge_paused:{profile.id}"))
        decision = evaluate_auto_merge_eligibility(
            profile,
            patch=patch,
            work_type=work_type,
            verify_passed=True,
            review_approved=True,
            pr_urls=pr_urls,
            staging_passed=True,
            circuit_breaker_tripped=circuit_breaker_tripped,
        )
        if not decision.eligible or self.hosting_factory is None:
            if profile.autonomy.auto_merge != "off" and pr_urls:
                self.journal.emit(
                    run_id,
                    "auto_merge",
                    "info",
                    {
                        "eligible": False,
                        "reason": decision.reason,
                        "matched_paths": list(decision.matched_paths),
                        "prod_files_count": decision.prod_files_count,
                        "test_files_count": decision.test_files_count,
                        "circuit_breaker_tripped": circuit_breaker_tripped,
                    },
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
        self._cleanup_ticket_context(profile.id, task.key)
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

    def _publish_and_open_prs(
        self,
        *,
        profile: ProjectProfile,
        ws: MultiRepoWorkspace,
        task: Task,
        run_id: str,
        patch: PatchSet,
        review_summary: str,
        agent_meta: dict[str, Any],
        attempt: int,
        conflict_plan: _ConflictPlan | None,
        receipt_store: ReceiptStore | None,
        can_publish: Callable[[], bool] | None,
    ) -> tuple[str, dict[str, str], dict[str, str], str]:
        ws.verify(check_bases=True)
        changed_count = sum(len(m) for m in patch.files_by_repo.values())

        if conflict_plan is not None:
            pub_res = publish_merge_resolution(
                profile,
                conflict_plan.branch,
                conflict_plan.old_commits,
                ws.bases,
                patch,
                can_publish=can_publish,
                commit_summary=f"Autofixer: resolve merge conflict for {task.key} on {conflict_plan.branch}",
            )
            pr_errors: dict[str, str] = {}
            if self.hosting_factory is not None:
                for alias in sorted(pub_res.commits):
                    if profile.repos[alias].delivery.mode == "draft_pr":
                        try:
                            push_branch_for_pr(profile.repos[alias], conflict_plan.branch)
                        except Exception as exc:
                            err_s = str(exc)[:240]
                            pr_errors[alias] = err_s
                            self.journal.emit(
                                run_id, "publish_pr", "rejected",
                                {"repo": alias, "branch": conflict_plan.branch, "error": err_s, "mode": "conflict_resolution"},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
            commits = dict(conflict_plan.prior_repos)
            commits.update(pub_res.commits)
            pr_urls = dict(conflict_plan.prior_pr_urls)
            self.journal.emit(
                run_id, "publish", "confirmed",
                {
                    "branch": conflict_plan.branch,
                    "commits": commits,
                    "pr_urls": pr_urls,
                    "mode": "conflict_resolution",
                    "resolved_repos": sorted(pub_res.commits),
                    **({"pr_errors": pr_errors} if pr_errors else {}),
                },
                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
            )
            resolved_desc = "; ".join(
                f"{a}: {', '.join(s.conflicting_files)}" for a, s in sorted(conflict_plan.seeds.items())
            )
            summary = build_published_summary(
                task_title=task.title,
                cause=f"Конфликт слияния ветки {conflict_plan.branch} ({resolved_desc}).",
                fix_summary=str(agent_meta.get("summary") or review_summary).strip(),
                review_summary=review_summary,
                branch=conflict_plan.branch,
                repo_count=len(commits),
                file_count=changed_count,
                pr_urls=pr_urls,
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
            return conflict_plan.branch, commits, pr_urls, summary

        pub = publish_multi_repo(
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
        pr_urls = {}
        pr_errors = {}
        if self.hosting_factory is not None:
            ordered_aliases = [a for a in profile.cross_repo.merge_order if a in pub.commits] + [
                a for a in sorted(pub.commits) if a not in profile.cross_repo.merge_order
            ]
            for alias in ordered_aliases:
                deliv = profile.repos[alias].delivery
                if deliv.mode == "draft_pr" and deliv.provider:
                    try:
                        provider = self.hosting_factory(deliv.provider)
                        pr_urls[alias] = provider.open_draft_pr(
                            repo_cfg=profile.repos[alias],
                            branch=pub.branch,
                            title=f"[{task.key}] {task.title}",
                            body=f"Automated PR for {task.key}.\n\n{review_summary}",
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
            if pr_urls:
                close_superseded_prs_for_task(
                    store=self.store,
                    journal=self.journal,
                    profile=profile,
                    task_key=task.key,
                    keep_pr_urls=set(pr_urls.values()),
                    hosting_factory=self.hosting_factory,
                    reason=f"Superseded by {pub.branch}",
                    apply=True,
                    active_run_id=run_id,
                )
        self.journal.emit(
            run_id, "publish", "confirmed",
            {"branch": pub.branch, "commits": pub.commits, "pr_urls": pr_urls, **({"pr_errors": pr_errors} if pr_errors else {})},
            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
        )
        summary = build_published_summary(
            task_title=task.title,
            cause=str(agent_meta.get("cause", "")),
            fix_summary=str(agent_meta.get("summary", "")) or review_summary,
            review_summary=review_summary,
            branch=pub.branch,
            repo_count=len(pub.commits),
            file_count=changed_count,
            pr_urls=pr_urls,
        )
        return pub.branch, pub.commits, pr_urls, summary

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
        resume_session: dict[str, Any] | None = None,
        tracker: Any | None = None,
        started_as_ready: bool | None = None,
    ) -> WorkflowOutcome:
        raw_original_description = task.description
        task = self._prepare_ticket_context(profile, task)
        matched_forbidden = match_forbidden_topic(
            f"{task.title}\n{raw_original_description}\n{task.description}",
            profile.autonomy.forbidden_topics,
        )
        if matched_forbidden:
            excl_summary = f"Задача исключена политикой проекта (запрещённая тема: «{matched_forbidden}»)."
            self.store.upsert_run(
                run_id=run_id,
                project_id=profile.id,
                board_id=task.board_id,
                task_key=task.key,
                task_version=task.version,
                work_type=work_type,
                complexity=complexity,
                status="deferred",
                summary=excl_summary,
                task_title=task.title,
                ticket_url=task.url,
                sprint_id=task.sprint_id,
                is_backlog=is_backlog,
            )
            if hasattr(self.store, "set_internal_task_stage"):
                try:
                    self.store.set_internal_task_stage(
                        task.board_id,
                        task.key,
                        "deferred",
                        project_id=profile.id,
                        title=task.title or None,
                    )
                except Exception:
                    pass
            self.journal.emit(
                str(uuid4()),
                "triage",
                "rejected",
                {"forbidden_topic": matched_forbidden, "summary": excl_summary},
                project_id=profile.id,
                run_id=run_id,
                task_key=task.key,
                task_version=task.version,
            )
            return WorkflowOutcome(
                run_id=run_id,
                status="deferred",
                summary=excl_summary,
                attempts=0,
                final_task=task,
            )
        self.store.upsert_run(
            run_id=run_id,
            project_id=profile.id,
            board_id=task.board_id,
            task_key=task.key,
            task_version=task.version,
            work_type=work_type,
            complexity=complexity,
            status="in_progress",
            task_title=task.title,
            ticket_url=task.url,
            sprint_id=task.sprint_id,
            is_backlog=is_backlog,
        )

        def _sync_stage(stage: str, suffix: str) -> None:
            del suffix
            if hasattr(self.store, "set_internal_task_stage"):
                try:
                    self.store.set_internal_task_stage(
                        task.board_id,
                        task.key,
                        stage,
                        project_id=profile.id,
                    )
                except Exception:
                    pass

        def _apply_triage(triage: dict[str, Any], *, defer: bool, suffix: str) -> None:
            nonlocal task, work_type
            del suffix
            if not triage:
                return
            t_title = str(triage.get("title") or "").strip() or None
            t_type = str(triage.get("type") or "").strip() or None
            if t_type == "Feature":
                work_type = "feature"
            elif t_type == "Bug":
                work_type = "bug"
            if t_title:
                task = replace(task, title=t_title)
            if hasattr(self.store, "set_internal_task_stage"):
                try:
                    self.store.set_internal_task_stage(
                        task.board_id,
                        task.key,
                        "deferred" if defer else "in_progress",
                        project_id=profile.id,
                        title=t_title,
                        work_type=work_type,
                    )
                except Exception:
                    pass

        available_labels: tuple[str, ...] = ()
        triage_applied = False
        _internal_row = (
            self.store.get_internal_task(task.board_id, task.key)
            if hasattr(self.store, "get_internal_task")
            else None
        )
        _started_as_ready = (
            bool(started_as_ready)
            if started_as_ready is not None
            else bool(_internal_row and str(_internal_row.get("stage") or "") == "ready")
        )
        _sync_stage("in_progress", "start")

        if profile.mode == "self_repair" and self.self_repair_guard is not None:
            self.self_repair_guard.validate_profile(profile)

        if task.task_type in profile.backlog.skip_task_types:
            msg = f"Skipped task_type={task.task_type!r}"
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status="skipped_type", summary=msg, is_backlog=is_backlog,
            )
            return WorkflowOutcome(run_id=run_id, status="skipped_type", summary=msg)

        total_tokens = 0
        total_cost = 0.0
        history: list[dict[str, Any]] = []
        last_error = ""
        tctx = self.store.get_task_context(profile.id, task.key) if hasattr(self.store, "get_task_context") else None
        tctx = tctx or {}
        task_root = self._task_dir_for(profile.id, task.key)
        task_ws_dir = (task_root / "workspace") if task_root is not None else None
        task_reviewer_dir = (task_root / "reviewer") if task_root is not None else None
        worker_cid = str(tctx.get("worker_conversation_id") or "").strip()
        worker_provider = str(tctx.get("worker_provider") or "").strip()
        worker_model = str(tctx.get("worker_model") or "").strip()
        worker_turns = int(tctx.get("worker_turns") or 0)
        reviewer_cid = str(tctx.get("reviewer_conversation_id") or "").strip()
        reviewer_provider = str(tctx.get("reviewer_provider") or "").strip()
        reviewer_model = str(tctx.get("reviewer_model") or "").strip()
        reviewer_turns = int(tctx.get("reviewer_turns") or 0)
        handoff_summary = str(tctx.get("handoff_summary") or "").strip()
        saved_base_commits = dict(tctx.get("base_commits") or {})
        last_cause = ""
        last_verify_summary = ""
        last_review_summary = ""
        last_review_findings: tuple[str, ...] = ()
        active_session_dir: Path | None = (
            Path(str(resume_session["session_dir"]))
            if resume_session and str(resume_session.get("session_dir") or "").strip()
            else task_root
        )
        paused_cleanly = False
        terminal_done = False

        def _save_task_ctx(*, bases: dict[str, str] | None = None) -> None:
            if not hasattr(self.store, "upsert_task_context"):
                return
            self.store.upsert_task_context(
                profile.id,
                task.key,
                task_dir=str(task_root) if task_root is not None else "",
                base_commits=bases,
                worker_conversation_id=worker_cid,
                worker_provider=worker_provider,
                worker_model=worker_model,
                worker_turns=worker_turns,
                reviewer_conversation_id=reviewer_cid,
                reviewer_provider=reviewer_provider,
                reviewer_model=reviewer_model,
                reviewer_turns=reviewer_turns,
                handoff_summary=handoff_summary,
            )

        def _defer_for_infra(
            *,
            stage_name: str,
            reason: str,
            err_kind: ErrorKind,
            attempt_num: int,
            set_global_llm: bool = False,
            bases_map: dict[str, str] | None = None,
            checkpoint_patch: PatchSet | None = None,
            extra_details: dict[str, Any] | None = None,
        ) -> WorkflowOutcome:
            clean_reason = redact_text(reason)[:280]
            if checkpoint_patch is not None and conflict_plan is None:
                self._persist_checkpoint(profile, task.key, checkpoint_patch, bases=bases_map)
            if bases_map is not None:
                _save_task_ctx(bases=bases_map)
            task_bo = record_backoff_failure(
                self.store,
                f"infra_backoff:{profile.id}:{task.key}",
                reason=clean_reason,
                kind=err_kind,
            )
            global_bo: dict[str, Any] | None = None
            if set_global_llm:
                global_bo = record_backoff_failure(
                    self.store,
                    "infra_backoff:llm",
                    reason=clean_reason,
                    kind=err_kind,
                )
                if err_kind == "auth_expired" and hasattr(self.store, "set_flag"):
                    self.store.set_flag("outage_alert:llm_auth", clean_reason)
            if err_kind == "auth_expired" and stage_name == "ui_stage_verify":
                defer_summary = f"Ожидает обновление браузерной сессии ({stage_name}): {clean_reason}"
            elif err_kind == "auth_expired":
                defer_summary = f"Ожидает авторизацию ИИ-провайдера ({stage_name}): {clean_reason}"
            else:
                defer_summary = f"Ожидает восстановление сервиса ({stage_name}): {clean_reason}"
            ev_details: dict[str, Any] = {
                "kind": err_kind,
                "reason": clean_reason,
                "retry_after": task_bo.get("retry_after", ""),
                "attempts": task_bo.get("attempts", 1),
                **({"global_llm_backoff": global_bo.get("retry_after", "")} if global_bo else {}),
            }
            if extra_details:
                ev_details.update(extra_details)
            self.journal.emit(
                str(uuid4()),
                stage_name,
                "deferred",
                ev_details,
                project_id=profile.id,
                run_id=run_id,
                task_key=task.key,
                task_version=task.version,
                attempt=attempt_num,
            )
            self.store.upsert_run(
                run_id=run_id,
                project_id=profile.id,
                board_id=task.board_id,
                task_key=task.key,
                task_version=task.version,
                work_type=work_type,
                complexity=complexity,
                status="deferred_infra",
                task_title=task.title,
                ticket_url=task.url,
                sprint_id=task.sprint_id,
                summary=defer_summary,
                tokens_used=total_tokens,
                cost_usd=total_cost,
                is_backlog=is_backlog,
            )
            if hasattr(self.store, "set_internal_task_stage"):
                self.store.set_internal_task_stage(
                    task.board_id,
                    task.key,
                    "ready",
                    project_id=profile.id,
                    title=task.title or None,
                )
            return WorkflowOutcome(
                run_id=run_id,
                status="deferred_infra",
                summary=defer_summary,
                attempts=attempt_num,
                tokens_used=total_tokens,
                cost_usd=total_cost,
                final_task=task,
            )

        conflict_plan: _ConflictPlan | None = None
        try:
            with self.budgets.acquire_slot(profile.id, profile.max_concurrency):
                with ExitStack() as ws_stack:
                    try:
                        ws = ws_stack.enter_context(open_multi_repo_workspace(profile, task.key, task.version))
                    except (ValueError, subprocess.SubprocessError, OSError) as exc:
                        err_msg = f"Workspace setup failed: {exc}"
                        ws_kind = classify_error(exc, text=err_msg)
                        if ws_kind == "transient_infra":
                            return _defer_for_infra(
                                stage_name="workspace",
                                reason=err_msg,
                                err_kind=ws_kind,
                                attempt_num=0,
                            )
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

                    conflict_plan = self._build_conflict_plan(profile, ws, task.key)
                    workspace_needs_refresh = bool(
                        task_ws_dir is not None
                        and (not task_ws_dir.is_dir() or (saved_base_commits and saved_base_commits != ws.bases))
                    )
                    base_refreshed_notice = bool(saved_base_commits and saved_base_commits != ws.bases)
                    _save_task_ctx(bases=ws.bases)
                    if conflict_plan is not None:
                        self.store.upsert_run(
                            run_id=run_id, project_id=profile.id, board_id=task.board_id,
                            task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                            status="fixing", task_title=task.title, ticket_url=task.url, sprint_id=task.sprint_id,
                            is_backlog=is_backlog,
                        )
                        _sync_stage("fixing", "conflict-start")
                    max_attempts = profile.models.max_attempts
                    last_patch: PatchSet | None = (
                        None
                        if conflict_plan is not None
                        else self._load_saved_checkpoint(
                            profile,
                            task.key,
                            current_bases=ws.bases,
                            fallback_bases=saved_base_commits,
                        )
                    )
                    pending_resume = dict(resume_session) if resume_session is not None else None

                    for attempt in range(1, max_attempts + 1):
                        self.budgets.check_allowed(profile.id, profile.budgets, run_id=run_id)
                        edit_ok = False
                        inline_tries = 2 if conflict_plan is not None else 1
                        patch: PatchSet | None = None
                        model_used = ""
                        agent_meta: dict[str, Any] = {}

                        if pending_resume is not None and str(pending_resume.get("resume_mode") or "") == "verify_now":
                            r_sdir = Path(str(pending_resume.get("session_dir") or ""))
                            r_wdir = r_sdir / "workspace"
                            pending_resume = None
                            if hasattr(self.store, "upsert_live_session"):
                                self.store.upsert_live_session(
                                    run_id=run_id,
                                    project_id=profile.id,
                                    board_id=task.board_id,
                                    task_key=task.key,
                                    task_version=task.version,
                                    stage="verify",
                                    attempt=attempt,
                                    status="running",
                                    resume_mode="",
                                    resume_prompt="",
                                )
                            try:
                                patch = collect_patch_from_dir(profile, ws.files_by_repo(), r_wdir)
                                model_used = str((resume_session or {}).get("model") or "interactive_session")
                                edited = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                                agent_meta = {
                                    "cause": f"Interactive session edits ({', '.join(edited[:5])})",
                                    "summary": f"Edited interactively: {', '.join(edited[:5])}",
                                    "edited_files": edited,
                                }
                                edit_ok = True
                            except (ValueError, OSError) as exc:
                                last_error = str(exc)
                                history.append({"attempt": attempt, "stage": "edit", "failure": last_error})
                                self.journal.emit(
                                    run_id, "edit", "rejected", {"error": last_error},
                                    project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                )
                                continue
                        else:
                            for inline_try in range(inline_tries):
                                seed_overlay = (
                                    last_patch.files_by_repo
                                    if last_patch is not None
                                    else (conflict_plan.seed_overlay if conflict_plan is not None else None)
                                )
                                tier = self.router.select_worker_tier(profile.models, attempt=attempt, project_id=profile.id)
                                is_agy = tier.provider == "agy"
                                cur_resume_conv = ""
                                cur_resume_prompt = ""
                                delta_prompt = ""
                                if pending_resume is not None:
                                    cur_resume_conv = str(pending_resume.get("conversation_id") or "").strip()
                                    cur_resume_prompt = str(pending_resume.get("resume_prompt") or "").strip()
                                    if str(pending_resume.get("session_dir") or "").strip():
                                        active_session_dir = Path(str(pending_resume["session_dir"]))
                                    pending_resume = None
                                elif (
                                    is_agy
                                    and worker_cid
                                    and worker_provider == tier.provider
                                    and worker_model == tier.model
                                    and worker_turns < MAX_WORKER_SESSION_TURNS
                                    and active_session_dir is not None
                                    and (active_session_dir / "gemini").is_dir()
                                ):
                                    cur_resume_conv = worker_cid
                                    delta_parts: list[str] = []
                                    if base_refreshed_notice:
                                        delta_parts.append(
                                            "Target branch updated; /workspace was refreshed with your previous edits preserved."
                                        )
                                        base_refreshed_notice = False
                                    if conflict_plan is not None:
                                        conf_desc = "; ".join(
                                            f"{a}: {', '.join(s.conflicting_files)}" for a, s in sorted(conflict_plan.seeds.items())
                                        )
                                        delta_parts.append(
                                            f"Resolve merge conflicts in /workspace ({conf_desc}). Leave ZERO Git conflict markers."
                                        )
                                    if history:
                                        last_h = history[-1]
                                        if last_h.get("stage") == "verify":
                                            delta_parts.append(f"Offline verification failed:\n{last_h.get('failure', '')}")
                                        elif last_h.get("stage") == "review":
                                            f_lines = "\n".join(f"- {f}" for f in (last_h.get("findings") or []))
                                            delta_parts.append(
                                                f"Independent reviewer rejected the patch:\n{last_h.get('summary', '')}"
                                                + (f"\nFindings:\n{f_lines}" if f_lines else "")
                                            )
                                        elif last_h.get("failure"):
                                            delta_parts.append(f"Previous attempt failed:\n{last_h['failure']}")
                                    elif handoff_summary:
                                        delta_parts.append(f"Continue work on {task.key} in /workspace.\n{handoff_summary}")
                                    delta_parts.append(
                                        "Fix the remaining issues directly in /workspace and briefly summarize what you changed."
                                    )
                                    delta_prompt = "\n\n".join(p for p in delta_parts if p)

                                if is_agy and active_session_dir is None and self.sessions_dir is not None:
                                    active_session_dir = self.sessions_dir / run_id
                                if is_agy and active_session_dir is not None:
                                    active_session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                                    try:
                                        (active_session_dir / "ctl" / "pause").unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                if hasattr(self.store, "upsert_live_session"):
                                    self.store.upsert_live_session(
                                        run_id=run_id,
                                        project_id=profile.id,
                                        board_id=task.board_id,
                                        task_key=task.key,
                                        task_version=task.version,
                                        work_type=work_type,
                                        complexity=complexity,
                                        provider=tier.provider,
                                        tier_name=tier.name,
                                        model=tier.model,
                                        effort=tier.effort,
                                        stage=f"edit_{attempt}",
                                        attempt=attempt,
                                        conversation_id=cur_resume_conv,
                                        status="running",
                                        interactive_supported=bool(is_agy and active_session_dir is not None),
                                        resume_mode="",
                                        resume_prompt="",
                                        session_dir=str(active_session_dir) if (is_agy and active_session_dir is not None) else "",
                                        base_commits=ws.bases,
                                        is_backlog=is_backlog,
                                    )
                                try:
                                    allow_defer = (
                                        attempt == 1
                                        and conflict_plan is None
                                        and not triage_applied
                                        and not _started_as_ready
                                        and task.status != "В очереди"
                                    )
                                    patch, tok_c, cost_c, model_used, agent_meta = self.stages.run_agentic_edit(
                                        profile=profile,
                                        workspace=ws,
                                        run_id=run_id,
                                        task=task,
                                        attempt=attempt,
                                        history=history,
                                        seed_overlay=seed_overlay,
                                        conflict_context=conflict_plan.context if conflict_plan is not None else None,
                                        timeout_s=900 if conflict_plan is not None else 1200,
                                        session_dir=active_session_dir if is_agy else None,
                                        resume_conversation_id=cur_resume_conv,
                                        resume_prompt=cur_resume_prompt,
                                        tier_override=tier,
                                        available_labels=available_labels,
                                        allow_defer=allow_defer,
                                        task_workspace_dir=(
                                            task_ws_dir
                                            if (task_ws_dir is not None and (active_session_dir is None or active_session_dir == task_root))
                                            else None
                                        ),
                                        handoff_summary=handoff_summary,
                                        delta_prompt=delta_prompt,
                                        refresh_workspace=workspace_needs_refresh,
                                    )
                                    workspace_needs_refresh = False
                                    total_tokens += tok_c
                                    total_cost += cost_c
                                    new_wcid = str(agent_meta.get("conversation_id") or "").strip()
                                    if new_wcid:
                                        worker_turns = (worker_turns + 1) if (agent_meta.get("resumed") and new_wcid == worker_cid) else 1
                                        worker_cid = new_wcid
                                        worker_provider = tier.provider
                                        worker_model = tier.model
                                    elif not is_agy:
                                        worker_cid = ""
                                        worker_provider = tier.provider
                                        worker_model = tier.model
                                        worker_turns = 1
                                    if agent_meta.get("cause"):
                                        last_cause = str(agent_meta["cause"]).strip()
                                    handoff_summary = build_handoff_summary(
                                        task_key=task.key,
                                        cause=last_cause,
                                        edited_files=agent_meta.get("edited_files") or (),
                                        verify_summary=last_verify_summary,
                                        review_summary=last_review_summary,
                                        review_findings=last_review_findings,
                                        previous_handoff=handoff_summary,
                                    )
                                    _save_task_ctx(bases=ws.bases)
                                    raw_triage = agent_meta.get("triage")
                                    triage_meta: dict[str, Any] = raw_triage if isinstance(raw_triage, dict) else {}
                                    if agent_meta.get("action") in ("already_done", "obsolete") and patch is None:
                                        act_status = str(agent_meta.get("action"))
                                        if not triage_applied and any(triage_meta.get(k) for k in ("title", "type", "labels", "priority", "summary")):
                                            _apply_triage(triage_meta, defer=False, suffix=f"triage-{attempt}")
                                            triage_applied = True
                                        _sync_stage("done", f"{act_status}-{attempt}")
                                        default_done = "Неактуально / не требует правок в коде" if act_status == "obsolete" else "Уже реализовано в коде"
                                        done_summary = str(agent_meta.get("summary") or default_done).strip()
                                        self.store.upsert_run(
                                            run_id=run_id,
                                            project_id=profile.id,
                                            board_id=task.board_id,
                                            task_key=task.key,
                                            task_version=task.version,
                                            work_type=work_type,
                                            complexity=complexity,
                                            status=act_status,
                                            task_title=task.title,
                                            summary=done_summary,
                                            tokens_used=total_tokens,
                                            cost_usd=total_cost,
                                            is_backlog=is_backlog,
                                        )
                                        self.journal.emit(
                                            run_id, "triage", "confirmed",
                                            {"model": model_used, "summary": done_summary, "action": act_status},
                                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                        )
                                        if hasattr(self.store, "delete_task_context"):
                                            cleanup_task_workspace_dir(self.store.delete_task_context(profile.id, task.key))
                                        terminal_done = True
                                        return WorkflowOutcome(
                                            run_id=run_id,
                                            status=act_status,
                                            summary=done_summary,
                                            attempts=attempt,
                                            tokens_used=total_tokens,
                                            cost_usd=total_cost,
                                            final_task=task,
                                        )
                                    if not triage_applied and any(triage_meta.get(k) for k in ("title", "type", "labels", "priority", "summary")):
                                        is_defer = agent_meta.get("action") == "defer" and patch is None
                                        _apply_triage(triage_meta, defer=is_defer, suffix=f"triage-{attempt}")
                                        triage_applied = True
                                        if is_defer:
                                            defer_summary = str(agent_meta.get("summary") or "Размечено и отложено как фича").strip()
                                            self.store.upsert_run(
                                                run_id=run_id,
                                                project_id=profile.id,
                                                board_id=task.board_id,
                                                task_key=task.key,
                                                task_version=task.version,
                                                work_type="feature",
                                                complexity=complexity,
                                                status="deferred",
                                                task_title=task.title,
                                                summary=defer_summary,
                                                tokens_used=total_tokens,
                                                cost_usd=total_cost,
                                                is_backlog=is_backlog,
                                            )
                                            self.journal.emit(
                                                run_id, "triage", "confirmed",
                                                {"model": model_used, "summary": defer_summary, "type": "Feature", "action": "defer"},
                                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                            )
                                            return WorkflowOutcome(
                                                run_id=run_id,
                                                status="deferred",
                                                summary=defer_summary,
                                                attempts=attempt,
                                                tokens_used=total_tokens,
                                                cost_usd=total_cost,
                                                final_task=task,
                                            )
                                    if patch is None:
                                        raise ValueError("model returned no edits")
                                    if agent_meta.get("conversation_id") and hasattr(self.store, "upsert_live_session"):
                                        self.store.upsert_live_session(
                                            run_id=run_id,
                                            project_id=profile.id,
                                            task_key=task.key,
                                            conversation_id=str(agent_meta["conversation_id"]),
                                            status="running",
                                            stage=f"verify_{attempt}",
                                        )
                                    if conflict_plan is not None:
                                        marker_hits = [
                                            f"{a}/{rel}"
                                            for a, files in sorted(patch.files_by_repo.items())
                                            for rel, content in sorted(files.items())
                                            if has_conflict_markers(content)
                                        ]
                                        if marker_hits:
                                            last_patch = patch
                                            raise ValueError(f"unresolved Git conflict markers remain in: {', '.join(marker_hits)}")
                                    edit_ok = True
                                    clear_backoff_flag(self.store, "infra_backoff:llm")
                                    if hasattr(self.store, "delete_flag"):
                                        self.store.delete_flag("outage_alert:llm_auth")
                                    break
                                except SessionPausedError as exc:
                                    paused_cleanly = True
                                    tok_p = int(exc.input_tokens) + int(exc.output_tokens)
                                    cost_p = float(exc.metadata.get("cost_usd", 0.0))
                                    total_tokens += tok_p
                                    total_cost += cost_p
                                    if active_session_dir is not None and (active_session_dir / "workspace").is_dir():
                                        try:
                                            partial = collect_patch_from_dir(profile, ws.files_by_repo(), active_session_dir / "workspace")
                                            if conflict_plan is None:
                                                self._persist_checkpoint(profile, task.key, partial, bases=ws.bases)
                                        except ValueError:
                                            pass
                                    pause_summary = "Сессия на паузе (ожидает оператора)"
                                    if hasattr(self.store, "upsert_live_session"):
                                        self.store.upsert_live_session(
                                            run_id=run_id,
                                            project_id=profile.id,
                                            board_id=task.board_id,
                                            task_key=task.key,
                                            task_version=task.version,
                                            conversation_id=exc.conversation_id,
                                            status="paused",
                                            stage=f"edit_{attempt}",
                                            attempt=attempt,
                                            interactive_supported=True,
                                            session_dir=str(active_session_dir) if active_session_dir is not None else "",
                                            base_commits=ws.bases,
                                            is_backlog=is_backlog,
                                        )
                                    self.store.upsert_run(
                                        run_id=run_id,
                                        project_id=profile.id,
                                        board_id=task.board_id,
                                        task_key=task.key,
                                        task_version=task.version,
                                        work_type=work_type,
                                        complexity=complexity,
                                        status="paused",
                                        summary=pause_summary,
                                        tokens_used=total_tokens,
                                        cost_usd=total_cost,
                                        is_backlog=is_backlog,
                                    )
                                    self.journal.emit(
                                        str(uuid4()),
                                        "session_pause",
                                        "paused",
                                        {
                                            "conversation_id": exc.conversation_id,
                                            "attempt": attempt,
                                            "summary": pause_summary,
                                        },
                                        project_id=profile.id,
                                        run_id=run_id,
                                        task_key=task.key,
                                        task_version=task.version,
                                        attempt=attempt,
                                    )
                                    return WorkflowOutcome(
                                        run_id=run_id,
                                        status="paused",
                                        summary=pause_summary,
                                        attempts=attempt,
                                        tokens_used=total_tokens,
                                        cost_usd=total_cost,
                                    )
                                except PartialAgenticEditError as exc:
                                    last_patch = exc.patch
                                    if conflict_plan is None:
                                        self._persist_checkpoint(profile, task.key, exc.patch, bases=ws.bases)
                                    last_error = str(exc)
                                    llm_kind = classify_error(exc, text=last_error, llm_context=True)
                                    is_mid_run_turn_timeout = (
                                        llm_kind == "transient_infra"
                                        and attempt < max_attempts
                                        and "timed out" in last_error.lower()
                                    )
                                    if llm_kind in ("transient_infra", "auth_expired") and not is_mid_run_turn_timeout:
                                        return _defer_for_infra(
                                            stage_name="edit",
                                            reason=last_error,
                                            err_kind=llm_kind,
                                            attempt_num=attempt,
                                            set_global_llm=True,
                                            bases_map=ws.bases,
                                            checkpoint_patch=exc.patch,
                                        )
                                    partial_files = sorted(f"{r}/{p}" for r, m in exc.patch.files_by_repo.items() for p in m)
                                    history.append({
                                        "attempt": attempt,
                                        "stage": "edit",
                                        "failure": last_error,
                                        "partial_files_preserved": partial_files,
                                    })
                                    self.journal.emit(
                                        run_id, "edit", "rejected",
                                        {"error": last_error, "partial_files_preserved": partial_files},
                                        project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                    )
                                    break
                                except (ValueError, OSError) as exc:
                                    last_error = str(exc)
                                    if not is_shell_or_tool_policy_rejection(exc):
                                        llm_kind = classify_error(exc, text=last_error, llm_context=True)
                                        if llm_kind in ("transient_infra", "auth_expired"):
                                            return _defer_for_infra(
                                                stage_name="edit",
                                                reason=last_error,
                                                err_kind=llm_kind,
                                                attempt_num=attempt,
                                                set_global_llm=True,
                                                bases_map=ws.bases,
                                                checkpoint_patch=last_patch,
                                            )
                                    failure_msg = (
                                        format_shell_policy_feedback(exc)
                                        if is_shell_or_tool_policy_rejection(exc)
                                        else last_error
                                    )
                                    history.append({"attempt": attempt, "stage": "edit", "failure": failure_msg})
                                    self.journal.emit(
                                        run_id, "edit", "rejected", {"error": last_error},
                                        project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                    )
                                    if inline_try + 1 < inline_tries and isinstance(exc, ValueError):
                                        self.budgets.check_allowed(profile.id, profile.budgets, run_id=run_id)
                                        continue
                                    break

                        if not edit_ok or patch is None:
                            continue

                        changed_qpaths = sorted(f"{r}/{p}" for r, m in patch.files_by_repo.items() for p in m)
                        if conflict_plan is None:
                            self._persist_checkpoint(profile, task.key, patch, bases=ws.bases)
                        self.journal.emit(
                            run_id, "edit", "confirmed",
                            {
                                "model": model_used,
                                "cause": str(agent_meta.get("cause", "")),
                                "files": changed_qpaths,
                                **({"mode": "conflict_resolution", "branch": conflict_plan.branch} if conflict_plan is not None else {}),
                            },
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )

                        if profile.mode == "self_repair" and self.self_repair_guard is not None:
                            self.self_repair_guard.validate_patch(profile, patch)

                        if "run_id" in inspect.signature(self.runner.verify).parameters:
                            verification = self.runner.verify(profile, ws.bases, patch, run_id=run_id)  # type: ignore[call-arg]
                        else:
                            verification = self.runner.verify(profile, ws.bases, patch)
                        self.journal.emit(
                            run_id, "verify", "confirmed" if verification.passed else "rejected",
                            {"summary": verification.summary, "model": model_used},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )
                        if (
                            conflict_plan is None
                            and work_type == "bug"
                            and not verification.passed
                            and (not verification.repro_failed_before)
                            and verification.repro_passed_after
                        ):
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
                            last_error = verification.summary
                            last_verify_summary = f"FAILED: {verification.summary}"
                            handoff_summary = build_handoff_summary(
                                task_key=task.key,
                                cause=last_cause,
                                edited_files=changed_qpaths,
                                verify_summary=last_verify_summary,
                                review_summary=last_review_summary,
                                review_findings=last_review_findings,
                                last_error=last_error,
                                previous_handoff=handoff_summary,
                            )
                            _save_task_ctx(bases=ws.bases)
                            history.append({
                                "attempt": attempt,
                                "stage": "verify",
                                "failure": verification.summary,
                                "files_edited": changed_qpaths,
                            })
                            if attempt < max_attempts:
                                self.store.upsert_run(
                                    run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                    task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                    status="fixing", task_title=task.title, tokens_used=total_tokens, cost_usd=total_cost,
                                    is_backlog=is_backlog,
                                )
                                _sync_stage("fixing", f"verify-fix-{attempt}")
                            continue

                        last_verify_summary = f"PASSED: {verification.summary}"
                        self.store.upsert_run(
                            run_id=run_id, project_id=profile.id, board_id=task.board_id,
                            task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                            status="in_review", task_title=task.title, tokens_used=total_tokens, cost_usd=total_cost,
                            is_backlog=is_backlog,
                        )
                        _sync_stage("in_review", f"review-{attempt}")
                        rev_resume_cid = (
                            reviewer_cid
                            if (
                                reviewer_cid
                                and reviewer_turns < MAX_REVIEWER_SESSION_TURNS
                                and task_reviewer_dir is not None
                                and (task_reviewer_dir / "gemini").is_dir()
                            )
                            else ""
                        )
                        try:
                            review = self.reviewer.review(
                                profile=profile,
                                run_id=run_id,
                                task=task,
                                patch=patch,
                                verification=verification,
                                workspace=ws,
                                session_dir=task_reviewer_dir,
                                resume_conversation_id=rev_resume_cid,
                                resume_provider=reviewer_provider,
                                resume_model=reviewer_model,
                                handoff_summary=handoff_summary,
                            )
                        except (OSError, ValueError, RejectedReply) as exc:
                            last_error = str(exc)
                            last_patch = patch
                            rev_kind = classify_error(exc, text=last_error, llm_context=True)
                            if rev_kind in ("transient_infra", "auth_expired"):
                                return _defer_for_infra(
                                    stage_name="review",
                                    reason=last_error,
                                    err_kind=rev_kind,
                                    attempt_num=attempt,
                                    set_global_llm=True,
                                    bases_map=ws.bases,
                                    checkpoint_patch=patch,
                                )
                            self.journal.emit(
                                run_id, "review", "rejected", {"model": "reviewer_failed", "error": last_error},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            history.append({
                                "attempt": attempt,
                                "stage": "review",
                                "failure": last_error,
                                "files_edited": changed_qpaths,
                            })
                            continue

                        clear_backoff_flag(self.store, "infra_backoff:llm")
                        if hasattr(self.store, "delete_flag"):
                            self.store.delete_flag("outage_alert:llm_auth")

                        total_tokens += review.tokens
                        total_cost += review.cost_usd
                        if review.conversation_id:
                            reviewer_turns = (reviewer_turns + 1) if (review.resumed and review.conversation_id == reviewer_cid) else 1
                            reviewer_cid = review.conversation_id
                            reviewer_provider = review.provider
                            reviewer_model = review.model
                        last_review_summary = review.summary
                        last_review_findings = review.findings
                        handoff_summary = build_handoff_summary(
                            task_key=task.key,
                            cause=last_cause,
                            edited_files=changed_qpaths,
                            verify_summary=last_verify_summary,
                            review_summary=last_review_summary,
                            review_findings=last_review_findings,
                            previous_handoff=handoff_summary,
                        )
                        _save_task_ctx(bases=ws.bases)
                        self.journal.emit(
                            run_id, "review", "confirmed" if review.approved else "rejected",
                            {"model": review.model, "summary": review.summary, "findings": list(review.findings)},
                            project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                        )
                        if not review.approved:
                            last_patch = patch
                            last_error = review.summary
                            history.append({
                                "attempt": attempt,
                                "stage": "review",
                                "summary": review.summary,
                                "findings": list(review.findings),
                                "files_edited": changed_qpaths,
                            })
                            if attempt < max_attempts:
                                self.store.upsert_run(
                                    run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                    task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                    status="fixing", task_title=task.title, tokens_used=total_tokens, cost_usd=total_cost,
                                    is_backlog=is_backlog,
                                )
                                _sync_stage("fixing", f"review-fix-{attempt}")
                            continue

                        pre_conflicts = check_patch_merge_conflicts(profile, ws.bases, patch, fetch=True)
                        if pre_conflicts:
                            conflict_desc = "; ".join(
                                f"{alias}: {', '.join(files)}" for alias, files in sorted(pre_conflicts.items())
                            )
                            last_patch = patch
                            last_error = f"Merge conflict with updated target branch: {conflict_desc}"
                            history.append({
                                "attempt": attempt,
                                "stage": "conflict",
                                "failure": last_error,
                                "conflicting_files": {k: list(v) for k, v in pre_conflicts.items()},
                            })
                            self.journal.emit(
                                run_id, "conflict", "rejected",
                                {"conflicts": {k: list(v) for k, v in pre_conflicts.items()}},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            continue

                        if profile.autonomy.stage_verify_cmd:
                            stage_payload = {
                                "project_id": profile.id,
                                "board_id": task.board_id,
                                "task_key": task.key,
                                "task_title": task.title,
                                "run_id": run_id,
                                "attempt": attempt,
                                "bases": dict(ws.bases),
                                "files": {a: sorted(fs) for a, fs in sorted(patch.files_by_repo.items())},
                                "unified_diff": patch.unified_diff,
                                "workspace_dir": str(active_session_dir / "workspace") if active_session_dir is not None else "",
                            }
                            hook_res = run_external_check_hook(
                                profile.autonomy.stage_verify_cmd,
                                stage_payload,
                                timeout_s=profile.autonomy.stage_verify_timeout_s,
                            )
                            if not hook_res.ok and hook_res.infra_error:
                                return _defer_for_infra(
                                    stage_name="stage_verify",
                                    reason=hook_res.summary,
                                    err_kind="transient_infra",
                                    attempt_num=attempt,
                                    set_global_llm=False,
                                    bases_map=ws.bases,
                                    checkpoint_patch=patch,
                                )
                            self.journal.emit(
                                str(uuid4()),
                                "stage_verify",
                                "confirmed" if hook_res.ok else "rejected",
                                {
                                    "ok": hook_res.ok,
                                    "summary": hook_res.summary,
                                    "details": hook_res.details[:1000],
                                    "returncode": hook_res.returncode,
                                    "timed_out": hook_res.timed_out,
                                    "infra_error": hook_res.infra_error,
                                },
                                project_id=profile.id,
                                run_id=run_id,
                                task_key=task.key,
                                task_version=task.version,
                                attempt=attempt,
                            )
                            if not hook_res.ok:
                                last_patch = patch
                                stage_feedback = (
                                    f"{hook_res.summary}\n{hook_res.details[:800]}"
                                    if hook_res.details
                                    else hook_res.summary
                                )
                                last_error = f"Стенд: {hook_res.summary}"
                                last_verify_summary = f"STAGING FAILED: {hook_res.summary}"
                                handoff_summary = build_handoff_summary(
                                    task_key=task.key,
                                    cause=last_cause,
                                    edited_files=changed_qpaths,
                                    verify_summary=last_verify_summary,
                                    review_summary=last_review_summary,
                                    review_findings=last_review_findings,
                                    last_error=stage_feedback[:600],
                                    previous_handoff=handoff_summary,
                                )
                                _save_task_ctx(bases=ws.bases)
                                history.append({
                                    "attempt": attempt,
                                    "stage": "stage_verify",
                                    "failure": stage_feedback,
                                    "files_edited": changed_qpaths,
                                })
                                if attempt < max_attempts:
                                    self.store.upsert_run(
                                        run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                        task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                        status="fixing", task_title=task.title, tokens_used=total_tokens, cost_usd=total_cost,
                                        is_backlog=is_backlog,
                                    )
                                    _sync_stage("fixing", f"stage-fix-{attempt}")
                                    continue
                                break

                        if profile.autonomy.ui_stage_verify_cmd and profile.autonomy.ui_path_patterns:
                            ui_files = match_ui_files(patch.files_by_repo, profile.autonomy.ui_path_patterns)
                            if ui_files:
                                ui_screenshots_dir = self.store.db_path.parent / "ui-artifacts" / run_id
                                ui_screenshots_dir.mkdir(parents=True, exist_ok=True)
                                ui_payload = {
                                    "project_id": profile.id,
                                    "board_id": task.board_id,
                                    "task_key": task.key,
                                    "task_title": task.title,
                                    "task_description": redact_text(task.description)[:4000],
                                    "summary": redact_text(last_cause or review.summary)[:1000],
                                    "run_id": run_id,
                                    "attempt": attempt,
                                    "bases": dict(ws.bases),
                                    "files": {a: sorted(fs) for a, fs in sorted(patch.files_by_repo.items())},
                                    "ui_files": ui_files,
                                    "unified_diff": patch.unified_diff,
                                    "screenshots_dir": str(ui_screenshots_dir),
                                }
                                ui_res = run_external_check_hook(
                                    profile.autonomy.ui_stage_verify_cmd,
                                    ui_payload,
                                    timeout_s=profile.autonomy.ui_verify_timeout_s,
                                    screenshots_dir=ui_screenshots_dir,
                                )
                                if not ui_res.screenshots:
                                    try:
                                        if ui_screenshots_dir.is_dir() and not any(ui_screenshots_dir.iterdir()):
                                            ui_screenshots_dir.rmdir()
                                    except OSError:
                                        pass
                                if not ui_res.ok and (ui_res.auth_expired or ui_res.infra_error):
                                    if ui_res.auth_expired and hasattr(self.store, "set_flag"):
                                        self.store.set_flag(
                                            f"outage_alert:ui_auth:{profile.id}",
                                            redact_text(ui_res.summary)[:240],
                                        )
                                    return _defer_for_infra(
                                        stage_name="ui_stage_verify",
                                        reason=ui_res.summary,
                                        err_kind="auth_expired" if ui_res.auth_expired else "transient_infra",
                                        attempt_num=attempt,
                                        set_global_llm=False,
                                        bases_map=ws.bases,
                                        checkpoint_patch=patch,
                                        extra_details={
                                            "ok": False,
                                            "auth_expired": ui_res.auth_expired,
                                            "infra_error": ui_res.infra_error,
                                            "summary": ui_res.summary,
                                            "details": ui_res.details[:1000],
                                        },
                                    )
                                if ui_res.ok and hasattr(self.store, "delete_flag"):
                                    self.store.delete_flag(f"outage_alert:ui_auth:{profile.id}")
                                ui_state = "info" if (ui_res.ok and ui_res.skipped) else ("confirmed" if ui_res.ok else "rejected")
                                self.journal.emit(
                                    str(uuid4()),
                                    "ui_stage_verify",
                                    ui_state,
                                    {
                                        "ok": ui_res.ok,
                                        "skipped": ui_res.skipped,
                                        "summary": ui_res.summary,
                                        "details": ui_res.details[:1000],
                                        "screenshots": list(ui_res.screenshots),
                                        "ui_files": ui_files,
                                        "returncode": ui_res.returncode,
                                        "timed_out": ui_res.timed_out,
                                        "infra_error": ui_res.infra_error,
                                        "auth_expired": ui_res.auth_expired,
                                    },
                                    project_id=profile.id,
                                    run_id=run_id,
                                    task_key=task.key,
                                    task_version=task.version,
                                    attempt=attempt,
                                )
                                if not ui_res.ok:
                                    last_patch = patch
                                    ui_feedback = (
                                        f"{ui_res.summary}\n{ui_res.details[:800]}"
                                        if ui_res.details
                                        else ui_res.summary
                                    )
                                    last_error = f"UI-проверка (стенд): {ui_res.summary}"
                                    last_verify_summary = f"UI STAGING FAILED: {ui_res.summary}"
                                    handoff_summary = build_handoff_summary(
                                        task_key=task.key,
                                        cause=last_cause,
                                        edited_files=changed_qpaths,
                                        verify_summary=last_verify_summary,
                                        review_summary=last_review_summary,
                                        review_findings=last_review_findings,
                                        last_error=ui_feedback[:600],
                                        previous_handoff=handoff_summary,
                                    )
                                    _save_task_ctx(bases=ws.bases)
                                    history.append({
                                        "attempt": attempt,
                                        "stage": "ui_stage_verify",
                                        "failure": ui_feedback,
                                        "files_edited": changed_qpaths,
                                    })
                                    if attempt < max_attempts:
                                        self.store.upsert_run(
                                            run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                            task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                            status="fixing", task_title=task.title, tokens_used=total_tokens, cost_usd=total_cost,
                                            is_backlog=is_backlog,
                                        )
                                        _sync_stage("fixing", f"ui-stage-fix-{attempt}")
                                        continue
                                    break

                        try:
                            branch, commits, pr_urls, summary = self._publish_and_open_prs(
                                profile=profile,
                                ws=ws,
                                task=task,
                                run_id=run_id,
                                patch=patch,
                                review_summary=review.summary,
                                agent_meta=agent_meta,
                                attempt=attempt,
                                conflict_plan=conflict_plan,
                                receipt_store=receipt_store,
                                can_publish=can_publish,
                            )
                        except ValueError as pub_exc:
                            if "base branch drifted" not in str(pub_exc):
                                pub_err = redact_text(str(pub_exc))[:400]
                                self.journal.emit(
                                    str(uuid4()), "publish", "rejected", {"error": pub_err},
                                    project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                                )
                                fail_summary = f"Ошибка публикации патча: {pub_err}"
                                self.store.upsert_run(
                                    run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                    task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                    status="failed", summary=fail_summary, task_title=task.title,
                                    tokens_used=total_tokens, cost_usd=total_cost, is_backlog=is_backlog,
                                )
                                _sync_stage("needs_attention", f"publish-error-{attempt}")
                                return WorkflowOutcome(
                                    run_id=run_id, status="failed", summary=fail_summary,
                                    attempts=attempt, tokens_used=total_tokens, cost_usd=total_cost,
                                    final_task=task,
                                )
                            drift_msg = str(pub_exc)
                            if conflict_plan is None:
                                self._persist_checkpoint(profile, task.key, patch, bases=ws.bases)
                            handoff_summary = build_handoff_summary(
                                task_key=task.key,
                                cause=last_cause,
                                edited_files=changed_qpaths,
                                verify_summary=last_verify_summary,
                                review_summary=last_review_summary,
                                review_findings=last_review_findings,
                                last_error=f"Target branch moved during publish ({drift_msg}); re-apply cleanly on fresh base.",
                                previous_handoff=handoff_summary,
                            )
                            _save_task_ctx(bases=ws.bases)
                            self.journal.emit(
                                run_id, "conflict", "deferred", {"reason": "base_drifted", "error": drift_msg},
                                project_id=profile.id, run_id=run_id, task_key=task.key, task_version=task.version, attempt=attempt,
                            )
                            drift_summary = f"Базовая ветка обновилась во время публикации ({drift_msg}); возвращено в очередь на повтор."
                            self.store.upsert_run(
                                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                                status="deferred_infra", summary=drift_summary, task_title=task.title,
                                tokens_used=total_tokens, cost_usd=total_cost, is_backlog=is_backlog,
                            )
                            _sync_stage("ready", f"base-drifted-{attempt}")
                            return WorkflowOutcome(
                                run_id=run_id, status="deferred_infra", summary=drift_summary,
                                attempts=attempt, tokens_used=total_tokens, cost_usd=total_cost,
                                final_task=task,
                            )

                        self._clear_checkpoint(profile, task.key)
                        if hasattr(self.store, "delete_flag"):
                            self.store.delete_flag(f"supervisor:crash_requeue:{profile.id}:{task.key}:{task.version}")
                            self.store.delete_flag(f"supervisor:crash_escalated:{profile.id}:{task.key}:{task.version}")
                        outcome = self._maybe_auto_merge(
                            profile=profile,
                            task=task,
                            run_id=run_id,
                            work_type=work_type,
                            complexity=complexity,
                            patch=patch,
                            branch=branch,
                            commits=commits,
                            pr_urls=pr_urls,
                            summary=summary,
                            attempt=attempt,
                            total_tokens=total_tokens,
                            total_cost=total_cost,
                            is_backlog=is_backlog,
                        )
                        if outcome.status in ("merged", "done", "already_done", "obsolete"):
                            terminal_done = True
                        return replace(outcome, final_task=task)

            short_err = format_short_error(last_error)
            fail_summary = f"Не удалось решить за {max_attempts} поп." + (f": {short_err}" if short_err else "")
            self.store.upsert_run(
                run_id=run_id, project_id=profile.id, board_id=task.board_id,
                task_key=task.key, task_version=task.version, work_type=work_type, complexity=complexity,
                status="failed", summary=fail_summary, tokens_used=total_tokens, cost_usd=total_cost,
                is_backlog=is_backlog,
            )
            return WorkflowOutcome(
                run_id=run_id, status="failed", summary=fail_summary,
                attempts=max_attempts, tokens_used=total_tokens, cost_usd=total_cost,
                final_task=task,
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
        finally:
            if not paused_cleanly:
                preserve = bool(not terminal_done and task_root is not None and active_session_dir == task_root)
                self._finalize_live_session(
                    run_id,
                    active_session_dir,
                    status="completed",
                    preserve_workspace=preserve,
                )
