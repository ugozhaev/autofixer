"""Compact autonomous background supervisor: outbox replay, stale run recovery, PR merge/conflict sync, runtime sync, and alerts."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Callable, cast
from uuid import uuid4

from ..core.budgets import BudgetManager, check_disk_space
from ..core.models import PatchSet, ProjectProfile, WorkType
from ..core.resilience import (
    classify_error,
    clear_backoff_flag,
    is_backoff_active,
    record_backoff_failure,
)
from ..core.security import redact_text
from ..core.summary import (
    format_approval_summary,
    format_problem_brief,
    format_run_summary,
    format_work_type_label,
)
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from ..trackers.base import TrackerAdapter
from ..trackers.outbox import flush_tracker_outbox, safe_transition
from ..vcs.merge import (
    close_superseded_prs_for_task,
    create_revert_pr_chain,
    evaluate_auto_merge_eligibility,
    execute_run_merge_chain,
)
from ..vcs.publish import check_merge_conflicts, recover_interrupted_publications
from ..vcs.workspace import git_run
from .hooks import match_ui_files, run_external_check_hook
from .stages import cleanup_task_workspace_dir

DONE_STATUSES = frozenset({"done", "closed", "resolved", "готово", "закрыта", "закрыт", "выполнено"})
_ACTIVE_BOARD_STATUSES = frozenset(
    {
        "в работе",
        "на ревью",
        "на исправлении",
        "in progress",
        "in_progress",
        "in review",
        "in_review",
        "fixing",
    }
)
_ORPHAN_TMP_PREFIXES = ("autofixer-",)


def _default_cleanup_dead_containers(run_id: str) -> list[str]:
    """Best-effort removal of lingering Docker containers labeled with a confirmed-dead run_id."""
    rid = str(run_id or "").strip()
    if not rid:
        return []
    try:
        proc = subprocess.run(
            ["docker", "ps", "-q", "--filter", f"label=autofixer.run_id={rid}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    cids = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not cids:
        return []
    try:
        subprocess.run(
            ["docker", "rm", "-f", *cids],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return cids


def _parse_iso(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _has_local_branch(repo_path: Path, branch: str) -> bool:
    try:
        git_run(repo_path.resolve(), "rev-parse", "--verify", f"refs/heads/{branch}", timeout=10)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _patch_from_run(prof: ProjectProfile, run: dict[str, Any]) -> PatchSet:
    """Reconstruct a PatchSet of touched paths per repo for policy evaluation during supervisor auto-merge."""
    raw_repos = run.get("repos")
    repos_map: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
    diff_text = str(run.get("diff_text") or "")
    files_by_repo: dict[str, dict[str, str]] = {}
    for alias, sha in sorted(repos_map.items()):
        repo_cfg = prof.repos.get(alias)
        if repo_cfg is None or not sha:
            continue
        rpath = repo_cfg.path.expanduser()
        if not (rpath / ".git").exists():
            continue
        try:
            raw = git_run(
                rpath.resolve(),
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                str(sha),
                timeout=15,
            )
            paths = [ln.strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            if paths:
                files_by_repo[alias] = {p: "" for p in paths}
        except (OSError, subprocess.SubprocessError):
            continue

    if not files_by_repo and diff_text:
        diff_paths = sorted(
            {
                ln[6:].strip()
                for ln in diff_text.splitlines()
                if ln.startswith("+++ b/") and ln[6:].strip() != "/dev/null"
            }
        )
        aliases = sorted(repos_map) or sorted(run.get("pr_urls") or {}) or sorted(prof.repos)
        if diff_paths and aliases:
            for alias in aliases:
                files_by_repo[alias] = {p: "" for p in diff_paths}
    return PatchSet(files_by_repo=files_by_repo, unified_diff=diff_text)


def _draft_pr_aliases(prof: ProjectProfile, repos_map: dict[str, Any]) -> list[str]:
    ordered = [a for a in prof.cross_repo.merge_order if a in repos_map] + [
        a for a in sorted(repos_map) if a not in prof.cross_repo.merge_order
    ]
    out: list[str] = []
    for alias in ordered:
        repo_cfg = prof.repos.get(alias)
        if repo_cfg is not None and repo_cfg.delivery.mode == "draft_pr" and repo_cfg.delivery.provider:
            out.append(alias)
    return out


class SupervisorEngine:
    """Periodic janitor that keeps worker runs, PRs, tracker outbox, and runtime clean."""

    def __init__(
        self,
        *,
        store: StateStore,
        journal: EventJournal,
        budgets: BudgetManager,
        profiles: list[ProjectProfile],
        trackers_by_board: dict[str, TrackerAdapter],
        notify_fn: Callable[[str], None] | None = None,
        notify_photo_fn: Callable[[Path, str], None] | None = None,
        notify_approval_fn: Callable[[str, str], None] | None = None,
        notify_merge_fn: Callable[[str, str], None] | None = None,
        is_run_active_fn: Callable[[dict[str, Any]], bool] | None = None,
        runtime_deploy_hook: Callable[[str, str], dict[str, Any]] | None = None,
        auto_runtime_deploy_hook: Callable[[], dict[str, Any]] | None = None,
        state_dir: Path | None = None,
        lease_factory: Callable[[], Any] | None = None,
        cleanup_containers_fn: Callable[[str], list[str]] | None = None,
        max_crash_requeues: int = 2,
        temp_dir: Path | None = None,
        disk_check_fn: Callable[[], dict[str, Any]] | None = None,
        hosting_factory: Callable[[str], Any] | None = None,
    ):
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.profiles = {p.id: p for p in profiles}
        self.trackers_by_board = trackers_by_board
        self.notify_fn = notify_fn
        self.notify_photo_fn = notify_photo_fn
        self.notify_approval_fn = notify_approval_fn
        self.notify_merge_fn = notify_merge_fn
        self.is_run_active_fn = is_run_active_fn
        self.runtime_deploy_hook = runtime_deploy_hook
        self.auto_runtime_deploy_hook = auto_runtime_deploy_hook
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.lease_factory = lease_factory
        self.cleanup_containers_fn = (
            cleanup_containers_fn if cleanup_containers_fn is not None else _default_cleanup_dead_containers
        )
        self.max_crash_requeues = max(0, int(max_crash_requeues))
        self.temp_dir = Path(temp_dir) if temp_dir is not None else None
        self.disk_check_fn = disk_check_fn
        self.hosting_factory = hosting_factory

    def _notify_once(
        self,
        flag_key: str,
        message: str,
        *,
        apply: bool,
        approval_id: str = "",
        merge_run_id: str = "",
    ) -> bool:
        if self.store.get_flag(flag_key) is not None:
            return False
        if apply:
            clean = redact_text(message)
            if approval_id and self.notify_approval_fn is not None:
                self.notify_approval_fn(approval_id, clean)
            elif merge_run_id and self.notify_merge_fn is not None:
                self.notify_merge_fn(merge_run_id, clean)
            elif self.notify_fn is not None:
                self.notify_fn(clean)
            self.store.set_flag(flag_key, "1")
        return True

    def _task_notification_context(self, run: dict[str, Any]) -> tuple[str, str]:
        """Return (type_suffix, task_brief_block) for task-scoped Telegram notifications."""
        bid = str(run.get("board_id") or "")
        tk = str(run.get("task_key") or "")
        it_row = (
            self.store.get_internal_task(bid, tk)
            if (bid and tk and hasattr(self.store, "get_internal_task"))
            else None
        )
        title = str(run.get("task_title") or (it_row.get("title") if it_row else "") or "")
        desc = str((it_row.get("description") if it_row else "") or "")
        if not desc and bid and tk and bid in self.trackers_by_board:
            try:
                ext_task = self.trackers_by_board[bid].get_task(tk)
                if ext_task is not None:
                    title = title or str(getattr(ext_task, "title", "") or "")
                    desc = str(getattr(ext_task, "description", "") or "")
                    if desc and hasattr(self.store, "set_internal_task_stage") and it_row is not None:
                        self.store.set_internal_task_stage(
                            bid,
                            tk,
                            str(it_row.get("stage") or "ready_to_merge"),
                            project_id=str(run.get("project_id") or it_row.get("project_id") or ""),
                            title=title or None,
                            description=desc,
                        )
            except Exception:
                pass
        wt_label = format_work_type_label(
            run.get("work_type") or (it_row.get("work_type") if it_row else ""),
            it_row.get("task_type") if it_row else "",
        )
        type_suffix = f" · {wt_label}" if wt_label else ""
        brief = format_problem_brief(title, desc)
        problem_block = f"{brief}\n" if brief else ""
        return type_suffix, problem_block

    def _safe_notify_once(self, flag_key: str, message: str, *, apply: bool) -> bool:
        """Send a deduplicated alert, falling back to direct notification if SQLite is unwritable (e.g. ENOSPC)."""
        try:
            return self._notify_once(flag_key, message, apply=apply)
        except sqlite3.OperationalError:
            if apply and self.notify_fn is not None:
                self.notify_fn(redact_text(message))
            return True

    def _check_disk(self) -> dict[str, Any] | None:
        if self.disk_check_fn is not None:
            return self.disk_check_fn()
        if self.state_dir is not None:
            return check_disk_space(self.state_dir, temp_dir=self.temp_dir)
        return None

    def _has_any_active_worker(self) -> bool:
        if self.lease_factory is not None:
            lease = self.lease_factory()
            try:
                if hasattr(lease, "has_any_held") and lease.has_any_held():
                    return True
            except OSError:
                return True
            finally:
                try:
                    lease.close()
                except Exception:
                    pass
        try:
            for r in self.store.list_runs(limit=100):
                if r.get("status") in ("running", "in_progress", "in_review", "fixing"):
                    if self.is_run_active_fn is None or self.is_run_active_fn(r):
                        return True
        except sqlite3.OperationalError:
            return True
        return False

    def _cleanup_workspaces_and_orphans(
        self,
        now: datetime,
        *,
        aggressive_disk: bool = False,
        prune_git_worktrees: bool = True,
    ) -> dict[str, int]:
        removed_tasks = 0
        removed_tmps = 0
        pruned_repos = 0
        removed_ui_artifacts = 0

        if hasattr(self.store, "list_task_contexts"):
            cutoff_ts = now.timestamp() - 14 * 86400
            failed_cutoff_ts = now.timestamp() - 86400
            try:
                contexts = self.store.list_task_contexts()
            except sqlite3.OperationalError:
                contexts = []
            for tctx in contexts:
                t_pid = str(tctx.get("project_id") or "")
                t_key = str(tctx.get("task_key") or "")
                if not t_pid or not t_key:
                    continue
                try:
                    latest_runs = self.store.list_runs_for_task(t_pid, t_key, limit=1)
                except sqlite3.OperationalError:
                    latest_runs = []
                latest_st = str(latest_runs[0].get("status") or "").lower() if latest_runs else ""
                it_stage = ""
                if hasattr(self.store, "find_internal_task_by_key"):
                    try:
                        it_row = self.store.find_internal_task_by_key(t_key, project_id=t_pid)
                        it_stage = str(it_row.get("stage") or "").lower() if it_row else ""
                    except sqlite3.OperationalError:
                        it_stage = ""
                is_active = (
                    latest_st in ("running", "in_progress", "in_review", "fixing", "paused", "deferred_infra")
                    or it_stage in ("unlabeled", "ready", "in_progress", "in_review", "fixing", "needs_attention")
                )
                if is_active:
                    continue
                is_done = latest_st in DONE_STATUSES or latest_st in ("done", "merged", "already_done", "obsolete", "closed_externally")
                is_old = False
                is_old_failed = False
                upd_iso = str(tctx.get("updated_at") or "")
                if upd_iso:
                    upd_dt = _parse_iso(upd_iso)
                    if upd_dt is not None:
                        is_old = upd_dt.timestamp() < cutoff_ts
                        is_old_failed = aggressive_disk and latest_st in ("failed", "budget_exhausted", "skipped_type") and upd_dt.timestamp() < failed_cutoff_ts
                if is_done or is_old or is_old_failed:
                    stored_dir = str(tctx.get("task_dir") or "")
                    try:
                        deleted_dir = self.store.delete_task_context(t_pid, t_key)
                        stored_dir = deleted_dir or stored_dir
                    except sqlite3.OperationalError:
                        pass
                    if stored_dir:
                        cleanup_task_workspace_dir(stored_dir)
                        removed_tasks += 1

        # Remove expired orphan /tmp/autofixer-* dirs ONLY when zero active workers hold a lease.
        tmp_root = self.temp_dir if self.temp_dir is not None else Path(tempfile.gettempdir())
        if tmp_root.is_dir() and not self._has_any_active_worker():
            ttl_s = 600.0 if aggressive_disk else 7200.0
            now_epoch = time.time()
            try:
                entries = list(tmp_root.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                if not any(entry.name.startswith(pref) for pref in _ORPHAN_TMP_PREFIXES):
                    continue
                try:
                    age = now_epoch - entry.stat().st_mtime
                except OSError:
                    continue
                if age >= ttl_s:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed_tmps += 1

        # Prune stale git worktree metadata (always safe: git only prunes missing directories).
        if prune_git_worktrees:
            seen_repos: set[Path] = set()
            for prof in self.profiles.values():
                for repo_cfg in prof.repos.values():
                    rpath = repo_cfg.path.resolve()
                    if rpath in seen_repos or not (rpath / ".git").exists():
                        continue
                    seen_repos.add(rpath)
                    try:
                        git_run(rpath, "worktree", "prune", timeout=15)
                        pruned_repos += 1
                    except (OSError, subprocess.SubprocessError):
                        pass

        # Prune expired UI verification screenshot directories (never follow symlinked artifact roots).
        ui_root = (self.state_dir if self.state_dir is not None else self.store.db_path.parent) / "ui-artifacts"
        if not ui_root.is_symlink() and ui_root.is_dir():
            ui_root_resolved = ui_root.resolve()
            ui_ttl_s = float(2 * 86400 if aggressive_disk else 14 * 86400)
            now_epoch = now.timestamp()
            try:
                ui_entries = list(ui_root_resolved.iterdir())
            except OSError:
                ui_entries = []
            for entry in ui_entries:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                try:
                    resolved_entry = entry.resolve()
                    if not resolved_entry.is_relative_to(ui_root_resolved) or resolved_entry == ui_root_resolved:
                        continue
                    age = now_epoch - entry.stat().st_mtime
                except OSError:
                    continue
                if age >= ui_ttl_s:
                    shutil.rmtree(resolved_entry, ignore_errors=True)
                    removed_ui_artifacts += 1

        return {
            "removed_tasks": removed_tasks,
            "removed_tmps": removed_tmps,
            "pruned_repos": pruned_repos,
            "removed_ui_artifacts": removed_ui_artifacts,
        }

    def _recover_crashed_board_card(
        self,
        *,
        prof: ProjectProfile,
        tracker: TrackerAdapter,
        run: dict[str, Any],
        stale_reason: str,
        apply: bool,
    ) -> dict[str, Any]:
        pid = str(run["project_id"])
        tk = str(run["task_key"])
        ver = int(run.get("task_version") or 0)
        run_bid = str(run.get("board_id") or prof.tracker.board_id)
        try:
            current_task = tracker.get_task(tk)
            cur_status = str(getattr(current_task, "status", "") or "").strip().lower()
            done_cols = set(DONE_STATUSES)
            if prof.tracker.done:
                done_cols.add(prof.tracker.done.strip().lower())
            if cur_status in done_cols:
                if apply and hasattr(self.store, "set_internal_task_stage"):
                    self.store.set_internal_task_stage(run_bid, tk, "done", project_id=pid, board_status=current_task.status)
                return {"board_action": "untouched", "board_status": current_task.status}
        except Exception:
            pass

        crash_flag = f"supervisor:crash_requeue:{pid}:{tk}:{ver}"
        try:
            prev_count = int(self.store.get_flag(crash_flag) or "0")
        except ValueError:
            prev_count = 0

        if prev_count < self.max_crash_requeues:
            new_count = prev_count + 1
            if apply:
                self.store.set_flag(crash_flag, str(new_count))
                if hasattr(self.store, "set_internal_task_stage"):
                    self.store.set_internal_task_stage(
                        str(run.get("board_id") or prof.tracker.board_id),
                        tk,
                        "ready",
                        project_id=pid,
                    )
            return {"board_action": "requeued", "crash_requeue_count": new_count, "target_column": "ready"}

        if apply:
            if hasattr(self.store, "set_internal_task_stage"):
                self.store.set_internal_task_stage(
                    str(run.get("board_id") or prof.tracker.board_id),
                    tk,
                    "needs_attention",
                    project_id=pid,
                )
            type_suffix, problem_line = self._task_notification_context(run)
            self._safe_notify_once(
                f"supervisor:crash_escalated:{pid}:{tk}:{ver}",
                f"[Autofixer · Повторный вылет] {pid} · {tk}{type_suffix}\n"
                f"{problem_line}"
                f"Воркер упал повторно после {prev_count} автоповторов ({redact_text(stale_reason)}). "
                "Задача переведена в «Требует внимания».",
                apply=True,
            )
        return {"board_action": "escalated", "crash_requeue_count": prev_count, "target_column": "needs_attention"}

    def sweep(
        self,
        *,
        apply: bool = False,
        stale_run_minutes: int = 45,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        report: dict[str, Any] = {
            "apply": apply,
            "global_paused": False,
            "disk": None,
            "outbox": {},
            "publication_recoveries": [],
            "stale_runs": [],
            "stale_sessions": [],
            "pr_backfills": [],
            "auto_merges": [],
            "merged_prs": [],
            "pr_conflicts": [],
            "closed_superseded_prs": [],
            "post_merge_checks": [],
            "ui_post_merge_checks": [],
            "pending_reverts": [],
            "runtime_deploy": [],
            "notifications": [],
            "errors": [],
        }

        # 0. Disk-space check + emergency cleanup and alert even when SQLite is unwritable.
        disk_res = self._check_disk()
        if disk_res is not None:
            if apply and not disk_res.get("ok", True):
                self._cleanup_workspaces_and_orphans(now, aggressive_disk=True, prune_git_worktrees=True)
                disk_res = self._check_disk() or disk_res
            report["disk"] = disk_res
            if not disk_res.get("ok", True):
                detail = str(disk_res.get("detail") or "low free disk space")
                report["errors"].append(f"disk_low: {detail}")
                alert_msg = f"[Autofixer · Мало места на диске] {detail}. Захват новых задач приостановлен."
                day_bucket = now.strftime("%Y-%m-%d-%H")
                if self._safe_notify_once(f"supervisor:disk_low:{day_bucket}", alert_msg, apply=apply):
                    report["notifications"].append({"type": "disk_low", "detail": detail})

        try:
            report["global_paused"] = self.budgets.is_paused(None)
        except sqlite3.OperationalError as exc:
            report["errors"].append(f"sqlite_error: {redact_text(str(exc))[:180]}")
            return report

        # 0a. Replay queued outbound tracker ops once boards are reachable again.
        if apply and self.trackers_by_board:
            report["outbox"] = flush_tracker_outbox(self.store, self.trackers_by_board, journal=self.journal)

        # 0a1. Deduplicated operator alert if LLM provider credentials expired.
        llm_auth_err = self.store.get_flag("outage_alert:llm_auth")
        if llm_auth_err:
            if self._notify_once(
                "supervisor:notified:llm_auth",
                f"[Autofixer · Авторизация ИИ] Провайдер ИИ вернул ошибку авторизации: {redact_text(llm_auth_err)[:220]}\n"
                "Новые задачи на ИИ временно отложены до восстановления доступа; доставка готовых PR продолжается.",
                apply=apply,
            ):
                report["notifications"].append({"type": "llm_auth", "detail": redact_text(llm_auth_err)[:220]})
        elif apply and hasattr(self.store, "delete_flag"):
            self.store.delete_flag("supervisor:notified:llm_auth")

        # Deduplicated operator alerts if browser UI verification auth expired on any project.
        if hasattr(self.store, "list_flags_with_prefix"):
            active_ui_auth: set[str] = set()
            for flag_key, err_val in self.store.list_flags_with_prefix("outage_alert:ui_auth:"):
                pid_auth = flag_key[len("outage_alert:ui_auth:") :].strip()
                if not pid_auth:
                    continue
                active_ui_auth.add(pid_auth)
                clean_err = redact_text(err_val)[:220]
                if self._notify_once(
                    f"supervisor:notified:ui_auth:{pid_auth}",
                    f"[Autofixer · UI авторизация] {pid_auth}\n"
                    f"Браузерная сессия для UI-проверки истекла ({clean_err}).\n"
                    "Обновите куку/сессию; авто-мердж не остановлен, откат не создавался.",
                    apply=apply,
                ):
                    report["notifications"].append({"type": "ui_auth", "project_id": pid_auth, "detail": clean_err})
            if apply and hasattr(self.store, "delete_flag"):
                for pid_known in self.profiles:
                    if pid_known not in active_ui_auth:
                        self.store.delete_flag(f"supervisor:notified:ui_auth:{pid_known}")

        # 0a2. Recover interrupted two-phase multi-repo publications before normal sweep work.
        if apply and self.state_dir is not None:
            report["publication_recoveries"] = recover_interrupted_publications(
                list(self.profiles.values()),
                self.state_dir,
                lease_factory=self.lease_factory,
                journal=self.journal,
            )

        # 0b. Periodic remote branch auto-sync for clean runtime checkout.
        auto_sync_result: dict[str, Any] | None = None
        if apply and self.auto_runtime_deploy_hook is not None:
            try:
                raw_auto = self.auto_runtime_deploy_hook()
                auto_res = dict(raw_auto) if isinstance(raw_auto, dict) else {"ok": bool(raw_auto)}
            except Exception as exc:
                auto_res = {"ok": False, "status": "failed", "error": redact_text(str(exc))[:300]}
            auto_sync_result = auto_res
            if auto_res.get("ok"):
                if auto_res.get("status") in ("deployed", "scheduled_restart") or auto_res.get("synced_files"):
                    report["runtime_deploy"].append({"project_id": "autofixer-self", "task_key": "auto_sync", **auto_res})
            else:
                report["runtime_deploy"].append({"project_id": "autofixer-self", "task_key": "auto_sync", **auto_res})
                err_txt = str(auto_res.get("error") or auto_res.get("status") or "runtime auto-sync failed")
                report["errors"].append(f"runtime_auto_sync: {redact_text(err_txt)[:240]}")
                sha_key = str(auto_res.get("target_sha") or "head")[:12]
                alert_msg = (
                    f"[Autofixer] Автообновление runtime с удалённой ветки не удалось "
                    f"(status={auto_res.get('status') or 'failed'}): {redact_text(err_txt)[:220]}."
                )
                if self._notify_once(f"supervisor:runtime_auto_sync_failed:{sha_key}", alert_msg, apply=apply):
                    report["notifications"].append(alert_msg)

        # 1. Recover dead/abandoned running runs using real liveness (lease lock) + latest event activity.
        cutoff_stale = now - timedelta(minutes=stale_run_minutes)
        cutoff_dead_grace = now - timedelta(minutes=2)
        recovered_run_ids: set[str] = set()
        for run in self.store.list_runs(limit=100):
            if run.get("status") not in ("running", "in_progress", "in_review", "fixing"):
                continue
            last_activity = _parse_iso(str(run.get("updated_at", "")))
            for ev in self.store.list_events(run_id=str(run["run_id"]), limit=5):
                ev_dt = _parse_iso(str(ev.get("occurred_at", "")))
                if ev_dt is not None and (last_activity is None or ev_dt > last_activity):
                    last_activity = ev_dt
            if last_activity is None:
                continue

            if self.is_run_active_fn is not None:
                try:
                    if self.is_run_active_fn(run):
                        continue
                except Exception:
                    pass
                if last_activity > cutoff_dead_grace:
                    continue
                stale_reason = "No active worker holds task lease (process exited unexpectedly)"
            else:
                if last_activity > cutoff_stale:
                    continue
                stale_reason = f"No activity recorded for {max(1, int((now - last_activity).total_seconds() // 60))} min"

            age_min = max(1, int((now - last_activity).total_seconds() // 60))
            item: dict[str, Any] = {
                "run_id": run["run_id"],
                "project_id": run["project_id"],
                "task_key": run["task_key"],
                "age_min": age_min,
                "reason": stale_reason,
            }
            if apply:
                self.store.upsert_run(
                    run_id=run["run_id"],
                    project_id=run["project_id"],
                    board_id=run["board_id"],
                    task_key=run["task_key"],
                    task_version=run["task_version"],
                    work_type=run["work_type"],
                    complexity=run["complexity"],
                    status="failed",
                    summary=f"Recovered by supervisor: {stale_reason}",
                    tokens_used=int(run.get("tokens_used", 0)),
                    cost_usd=float(run.get("cost_usd", 0.0)),
                    is_backlog=bool(run.get("is_backlog", False)),
                )
                if hasattr(self.store, "transition_live_session_status"):
                    closed_sess = self.store.transition_live_session_status(
                        str(run["run_id"]),
                        expected_statuses=("running", "pausing", "chatting"),
                        new_status="failed",
                        last_error=stale_reason,
                    )
                    if closed_sess is not None:
                        item["live_session_recovered"] = "failed"
                        recovered_run_ids.add(str(run["run_id"]))
                removed_cids = self.cleanup_containers_fn(str(run["run_id"]))
                if removed_cids:
                    item["removed_containers"] = removed_cids
                prof = self.profiles.get(str(run["project_id"]))
                tracker = self.trackers_by_board.get(prof.tracker.board_id) if prof is not None else None
                if prof is not None and tracker is not None:
                    board_res = self._recover_crashed_board_card(
                        prof=prof,
                        tracker=tracker,
                        run=run,
                        stale_reason=stale_reason,
                        apply=apply,
                    )
                    item.update(board_res)
                self.journal.emit(
                    str(uuid4()),
                    "supervisor_stale",
                    "confirmed",
                    item,
                    project_id=run["project_id"],
                    run_id=run["run_id"],
                    task_key=run["task_key"],
                    task_version=run["task_version"],
                )
            report["stale_runs"].append(item)

        # 1b. Independently recover orphaned live_sessions (never touch paused or resume_requested).
        if hasattr(self.store, "list_live_sessions") and hasattr(self.store, "transition_live_session_status"):
            for sess in self.store.list_live_sessions(status=("running", "pausing", "chatting"), limit=100):
                s_rid = str(sess.get("run_id") or "")
                if not s_rid or s_rid in recovered_run_ids:
                    continue
                s_status = str(sess.get("status") or "")
                s_updated = _parse_iso(str(sess.get("updated_at") or ""))
                if s_updated is None:
                    continue
                if s_status == "chatting":
                    if s_updated > cutoff_stale:
                        continue
                    s_item = {
                        "run_id": s_rid,
                        "project_id": sess.get("project_id", ""),
                        "task_key": sess.get("task_key", ""),
                        "previous_status": "chatting",
                        "new_status": "paused",
                        "reason": "Chat turn timed out or control server restarted",
                    }
                    report["stale_sessions"].append(s_item)
                    if apply:
                        self.store.transition_live_session_status(
                            s_rid,
                            expected_statuses=("chatting",),
                            new_status="paused",
                            last_error=s_item["reason"],
                        )
                    continue

                # running / pausing
                probe_row = {
                    "run_id": s_rid,
                    "project_id": sess.get("project_id", ""),
                    "board_id": sess.get("board_id", ""),
                    "task_key": sess.get("task_key", ""),
                }
                if self.is_run_active_fn is not None:
                    try:
                        if self.is_run_active_fn(probe_row):
                            continue
                    except Exception:
                        pass
                    if s_updated > cutoff_dead_grace:
                        continue
                    s_reason = "No active worker holds task lease (orphaned live session)"
                else:
                    if s_updated > cutoff_stale:
                        continue
                    s_reason = "Stale live session with no activity"

                s_item = {
                    "run_id": s_rid,
                    "project_id": sess.get("project_id", ""),
                    "task_key": sess.get("task_key", ""),
                    "previous_status": s_status,
                    "new_status": "failed",
                    "reason": s_reason,
                }
                if apply:
                    self.store.transition_live_session_status(
                        s_rid,
                        expected_statuses=("running", "pausing"),
                        new_status="failed",
                        last_error=s_reason,
                    )
                    removed_cids = self.cleanup_containers_fn(s_rid)
                    if removed_cids:
                        s_item["removed_containers"] = removed_cids
                report["stale_sessions"].append(s_item)

        # 2. Check published PRs for manual merges or conflicts against fresh target branches, and reconcile DONE.
        seen_tasks: set[tuple[str, str]] = set()
        for run in self.store.list_runs(limit=100):
            pid = str(run.get("project_id") or "")
            tk = str(run.get("task_key") or "")
            if not pid or not tk:
                continue
            key_pair = (pid, tk)
            if key_pair in seen_tasks:
                continue
            seen_tasks.add(key_pair)
            prof = self.profiles.get(pid)
            run_status = str(run.get("status") or "").strip().lower()
            if run_status in ("merged", "already_done", "obsolete"):
                if apply and prof is not None and prof.tracker.done:
                    bs = str(run.get("board_status") or "").strip().lower()
                    done_col = prof.tracker.done
                    if bs not in DONE_STATUSES and bs != done_col.strip().lower():
                        close_flag = f"supervisor:board_close:{pid}:{tk}"
                        if self.store.get_flag(close_flag) is None:
                            tracker = self.trackers_by_board.get(prof.tracker.board_id)
                            if tracker is not None:
                                moved_done = safe_transition(
                                    self.store,
                                    tracker,
                                    project_id=pid,
                                    board_id=prof.tracker.board_id,
                                    task=None,
                                    task_key=tk,
                                    target_column=done_col,
                                    idempotency_key=f"supervisor-reconcile-done-{pid}-{tk}",
                                )
                                if moved_done and hasattr(self.store, "sync_task_board_state"):
                                    self.store.sync_task_board_state(pid, tk, board_status=done_col)
                                self.store.set_flag(close_flag, "1")
                continue

            if run_status != "published" or not run.get("branch"):
                continue
            rid = str(run["run_id"])
            raw_prs = run.get("pr_urls")
            pr_map: dict[str, str] = dict(raw_prs) if isinstance(raw_prs, dict) and raw_prs else {}
            if prof is None:
                continue

            # 2a. Backfill missing draft PRs for published runs whose push/PR failed during a prior outage.
            raw_repos = run.get("repos")
            repos_map: dict[str, Any] = raw_repos if isinstance(raw_repos, dict) else {}
            draft_aliases = _draft_pr_aliases(prof, repos_map)
            missing_aliases = [a for a in draft_aliases if a not in pr_map]
            pr_just_backfilled = False
            if missing_aliases and self.hosting_factory is not None:
                pr_backoff_key = f"delivery_backoff:pr:{rid}"
                if not is_backoff_active(self.store, pr_backoff_key, now=now):
                    branch_name = str(run["branch"])
                    new_prs: dict[str, str] = {}
                    pr_failed = False
                    for alias in missing_aliases:
                        repo_cfg = prof.repos[alias]
                        if not _has_local_branch(repo_cfg.path, branch_name):
                            continue
                        if not apply:
                            report["pr_backfills"].append(
                                {"run_id": rid, "project_id": pid, "task_key": tk, "repo": alias, "status": "due"}
                            )
                            continue
                        try:
                            provider = self.hosting_factory(repo_cfg.delivery.provider)
                            title_txt = str(run.get("task_title") or tk).strip()
                            body_txt = f"Automated PR for {tk}.\n\n{str(run.get('summary') or '').strip()}"
                            pr_url = provider.open_draft_pr(
                                repo_cfg=repo_cfg,
                                branch=branch_name,
                                title=f"[{tk}] {title_txt}",
                                body=body_txt,
                                sibling_prs=dict(pr_map),
                                merge_order=prof.cross_repo.merge_order,
                            )
                            pr_map[alias] = pr_url
                            new_prs[alias] = pr_url
                            self.journal.emit(
                                str(uuid4()),
                                "publish_pr",
                                "confirmed",
                                {"repo": alias, "branch": branch_name, "pr_url": pr_url, "backfilled": True},
                                project_id=pid,
                                run_id=rid,
                                task_key=tk,
                                task_version=int(run.get("task_version") or 1),
                            )
                            report["pr_backfills"].append(
                                {
                                    "run_id": rid,
                                    "project_id": pid,
                                    "task_key": tk,
                                    "repo": alias,
                                    "pr_url": pr_url,
                                    "status": "backfilled",
                                }
                            )
                        except Exception as exc:
                            pr_failed = True
                            err_s = redact_text(str(exc))[:240]
                            err_kind = classify_error(exc, text=err_s)
                            if err_kind == "transient_infra":
                                record_backoff_failure(
                                    self.store,
                                    pr_backoff_key,
                                    reason=err_s,
                                    kind=err_kind,
                                    now=now,
                                )
                            self.journal.emit(
                                str(uuid4()),
                                "publish_pr",
                                "rejected",
                                {
                                    "repo": alias,
                                    "branch": branch_name,
                                    "error": err_s,
                                    "transient": err_kind == "transient_infra",
                                    "source": "supervisor",
                                },
                                project_id=pid,
                                run_id=rid,
                                task_key=tk,
                                task_version=int(run.get("task_version") or 1),
                            )
                            report["pr_backfills"].append(
                                {
                                    "run_id": rid,
                                    "project_id": pid,
                                    "task_key": tk,
                                    "repo": alias,
                                    "status": "deferred" if err_kind == "transient_infra" else "failed",
                                    "error": err_s,
                                }
                            )
                            break
                    if apply and new_prs:
                        self.store.upsert_run(
                            run_id=rid,
                            project_id=pid,
                            board_id=run["board_id"],
                            task_key=tk,
                            task_version=run["task_version"],
                            work_type=run["work_type"],
                            complexity=run["complexity"],
                            status="published",
                            branch=branch_name,
                            repos=repos_map,
                            pr_urls=pr_map,
                            diff_text=run.get("diff_text") or "",
                            summary=run.get("summary") or "",
                            task_title=run.get("task_title") or "",
                            ticket_url=run.get("ticket_url") or "",
                            sprint_id=run.get("sprint_id") or "",
                            tokens_used=int(run.get("tokens_used", 0)),
                            cost_usd=float(run.get("cost_usd", 0.0)),
                            is_backlog=bool(run.get("is_backlog", False)),
                        )
                    if apply and not pr_failed and all(a in pr_map for a in draft_aliases):
                        clear_backoff_flag(self.store, pr_backoff_key)
                        if new_prs:
                            pr_just_backfilled = True

            if not pr_map:
                continue

            checks = []
            for alias in sorted(pr_map):
                chk_repo_cfg = prof.repos.get(alias)
                if chk_repo_cfg is None:
                    continue
                try:
                    checks.append(check_merge_conflicts(chk_repo_cfg, str(run["branch"]), fetch=apply))
                except Exception as exc:
                    report["errors"].append(f"pr_conflict_check:{pid}/{tk}/{alias}: {redact_text(str(exc))[:180]}")

            if not checks:
                continue

            if len(checks) == len(pr_map) and all(c.already_merged for c in checks):
                entry = {"run_id": run["run_id"], "project_id": pid, "task_key": tk, "branch": run["branch"]}
                report["merged_prs"].append(entry)
                if apply:
                    self._finalize_merged_run(
                        prof=prof,
                        run=run,
                        pr_map=pr_map,
                        auto_sync_result=auto_sync_result,
                        report=report,
                        event_details={"branch": run["branch"], "pr_urls": pr_map},
                        summary_prefix="",
                    )
                continue

            conflicted = [c for c in checks if c.has_conflicts]
            if not conflicted:
                # 2b. Retry pending safe auto-merge if PRs were just backfilled or prior auto_merge hit transient infra error.
                if (
                    self.hosting_factory is not None
                    and prof.autonomy.auto_merge in ("all", "safe")
                    and all(a in pr_map for a in draft_aliases)
                    and self.store.get_flag(f"auto_merge_paused:{pid}") is None
                ):
                    merge_backoff_key = f"delivery_backoff:merge:{rid}"
                    if not is_backoff_active(self.store, merge_backoff_key, now=now):
                        run_evs = self.store.list_events(run_id=rid, limit=40)
                        stage_ok = (not prof.autonomy.stage_verify_cmd) or any(
                            ev.get("stage") == "stage_verify" and ev.get("state") == "confirmed" for ev in run_evs
                        )
                        latest_am = next((ev for ev in run_evs if ev.get("stage") == "auto_merge"), None)
                        retry_candidate = pr_just_backfilled
                        if not retry_candidate and latest_am is not None and latest_am.get("state") == "rejected":
                            raw_am_det = latest_am.get("details")
                            am_det: dict[str, Any] = raw_am_det if isinstance(raw_am_det, dict) else {}
                            raw_blockers = am_det.get("blockers")
                            if isinstance(raw_blockers, list) and raw_blockers:
                                retry_candidate = all(
                                    classify_error(text=str(b)) == "transient_infra" for b in raw_blockers
                                )
                            elif am_det.get("eligible") is not False:
                                retry_candidate = classify_error(text=str(am_det.get("reason") or "")) == "transient_infra"
                        if retry_candidate and stage_ok:
                            patch_obj = _patch_from_run(prof, run)
                            raw_wt = str(run.get("work_type") or "bug")
                            wt_val: WorkType = cast(
                                WorkType,
                                raw_wt if raw_wt in ("bug", "feature", "refactor", "test", "docs") else "bug",
                            )
                            decision = evaluate_auto_merge_eligibility(
                                prof,
                                patch=patch_obj,
                                work_type=wt_val,
                                verify_passed=True,
                                review_approved=True,
                                pr_urls=pr_map,
                                staging_passed=stage_ok,
                                circuit_breaker_tripped=False,
                            )
                            if decision.eligible:
                                if not apply:
                                    report["auto_merges"].append(
                                        {"run_id": rid, "project_id": pid, "task_key": tk, "status": "due"}
                                    )
                                else:
                                    chain = execute_run_merge_chain(
                                        prof,
                                        pr_urls=pr_map,
                                        branch=str(run["branch"]),
                                        hosting_factory=self.hosting_factory,
                                    )
                                    if chain["merged"]:
                                        clear_backoff_flag(self.store, merge_backoff_key)
                                        self._finalize_merged_run(
                                            prof=prof,
                                            run=run,
                                            pr_map=pr_map,
                                            auto_sync_result=auto_sync_result,
                                            report=report,
                                            event_details={
                                                "actor": "supervisor:auto_merge",
                                                "auto_merge": prof.autonomy.auto_merge,
                                                "branch": run["branch"],
                                                "pr_urls": pr_map,
                                                "order": chain["order"],
                                                "results": chain["results"],
                                            },
                                            summary_prefix="[Автосмерджено] ",
                                        )
                                        report["auto_merges"].append(
                                            {
                                                "run_id": rid,
                                                "project_id": pid,
                                                "task_key": tk,
                                                "branch": run["branch"],
                                                "pr_urls": pr_map,
                                                "status": "merged",
                                            }
                                        )
                                    else:
                                        blockers = [str(b) for b in (chain.get("blockers") or [])]
                                        is_transient = bool(blockers) and all(
                                            classify_error(text=b) == "transient_infra" for b in blockers
                                        )
                                        if is_transient:
                                            record_backoff_failure(
                                                self.store,
                                                merge_backoff_key,
                                                reason="; ".join(blockers),
                                                kind="transient_infra",
                                                now=now,
                                            )
                                        else:
                                            clear_backoff_flag(self.store, merge_backoff_key)
                                        self.journal.emit(
                                            str(uuid4()),
                                            "auto_merge",
                                            "rejected",
                                            {
                                                "blockers": blockers,
                                                "results": chain.get("results") or {},
                                                "transient": is_transient,
                                                "source": "supervisor",
                                            },
                                            project_id=pid,
                                            run_id=rid,
                                            task_key=tk,
                                            task_version=int(run.get("task_version") or 1),
                                        )
                                        report["auto_merges"].append(
                                            {
                                                "run_id": rid,
                                                "project_id": pid,
                                                "task_key": tk,
                                                "status": "deferred" if is_transient else "rejected",
                                                "blockers": blockers,
                                            }
                                        )
                continue

            target_sig = hashlib.sha256(
                "|".join(f"{c.repo}:{c.target_sha}" for c in conflicted).encode("utf-8")
            ).hexdigest()[:16]
            flag = f"supervisor:pr_conflict:{run['run_id']}:{target_sig}"
            if self.store.get_flag(flag):
                continue

            conflict_map = {c.repo: list(c.conflicting_files) for c in conflicted}
            conflict_lines = [
                f"- {c.repo}: {', '.join(c.conflicting_files) or 'конфликт слияния'}"
                for c in conflicted
            ]
            report["pr_conflicts"].append({
                "run_id": run["run_id"],
                "project_id": pid,
                "task_key": tk,
                "branch": run["branch"],
                "conflicts": conflict_map,
            })
            if apply:
                run_bid = str(run.get("board_id") or prof.tracker.board_id)
                moved_back = True
                if hasattr(self.store, "set_internal_task_stage"):
                    self.store.set_internal_task_stage(run_bid, tk, "ready", project_id=pid)
                if hasattr(self.store, "get_task_queue_control") and hasattr(self.store, "upsert_task_queue_control"):
                    existing_ctrl = self.store.get_task_queue_control(run_bid, tk)
                    if not (existing_ctrl and existing_ctrl.get("held")):
                        cur_prio = int(existing_ctrl.get("priority") or 0) if existing_ctrl else 0
                        self.store.upsert_task_queue_control(
                            board_id=run_bid,
                            task_key=tk,
                            project_id=pid,
                            priority=max(cur_prio, 500),
                            updated_by="supervisor:pr_conflict",
                        )
                self.store.upsert_run(
                    run_id=run["run_id"],
                    project_id=pid,
                    board_id=run["board_id"],
                    task_key=tk,
                    task_version=run["task_version"],
                    work_type=run["work_type"],
                    complexity=run["complexity"],
                    status="pr_conflict",
                    branch=run["branch"],
                    repos=run.get("repos") or {},
                    pr_urls=pr_map,
                    diff_text=run.get("diff_text") or "",
                    summary=redact_text(f"Конфликт ветки {run['branch']}:\n" + "\n".join(conflict_lines)),
                    tokens_used=int(run.get("tokens_used", 0)),
                    cost_usd=float(run.get("cost_usd", 0.0)),
                    is_backlog=bool(run.get("is_backlog", False)),
                )
                self.journal.emit(
                    str(uuid4()),
                    "pr_conflict",
                    "confirmed",
                    {"branch": run["branch"], "conflicts": conflict_map, "requeued": moved_back},
                    project_id=pid,
                    run_id=run["run_id"],
                    task_key=tk,
                    task_version=run["task_version"],
                )
                type_suffix, problem_line = self._task_notification_context(run)
                self._notify_once(
                    flag,
                    f"[Autofixer · Конфликт PR] {pid} · {tk}{type_suffix}\n"
                    f"{problem_line}"
                    + "\n".join(conflict_lines)
                    + f"\nВозвращено в {prof.tracker.todo} для авторазрешения.",
                    apply=True,
                )

        # 3. Deduplicated notifications for pending intake approvals & PRs awaiting manual merge.
        for ap in self.store.list_approvals(status="pending"):
            ap_id = str(ap["approval_id"])
            flag = f"supervisor:notified:approval:{ap_id}"
            payload = ap.get("payload") or {}
            tk = str(payload.get("task_key") or ap.get("run_id", "")[:8])
            msg = f"[Autofixer · Нужно решение] {ap['project_id']} · {tk}\n{format_approval_summary(ap)}"
            if self._notify_once(flag, msg, apply=apply, approval_id=ap_id):
                report["notifications"].append({"type": "approval", "id": ap_id, "project_id": ap["project_id"], "task_key": tk})

        for run in self.store.list_runs(limit=30):
            if run.get("status") != "published" or not run.get("branch"):
                continue
            rid = str(run["run_id"])
            if is_backoff_active(self.store, f"delivery_backoff:pr:{rid}", now=now) or is_backoff_active(
                self.store, f"delivery_backoff:merge:{rid}", now=now
            ):
                continue
            flag = f"supervisor:notified:published:{rid}"
            human = format_run_summary(run)
            raw_prs = run.get("pr_urls")
            pr_map = raw_prs if isinstance(raw_prs, dict) else {}
            pr_block = (
                "\nPR:\n" + "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_map.items()))
                if pr_map and "PR:" not in human
                else ""
            )
            type_suffix, problem_line = self._task_notification_context(run)
            gate_note = ""
            try:
                run_evs = self.store.list_events(run_id=rid, limit=15)
                for ev in run_evs:
                    if ev.get("stage") == "stage_verify" and ev.get("state") == "rejected":
                        raw_det = ev.get("details")
                        det: dict[str, Any] = raw_det if isinstance(raw_det, dict) else {}
                        s_sum = str(det.get("summary") or "").strip()
                        if s_sum:
                            gate_note = f"Стенд: {s_sum}\n"
                            break
                    if ev.get("stage") == "auto_merge":
                        raw_det2 = ev.get("details")
                        det2: dict[str, Any] = raw_det2 if isinstance(raw_det2, dict) else {}
                        r_txt = str(det2.get("reason") or "").strip()
                        if r_txt and det2.get("eligible") is False:
                            gate_note = f"Ручной мердж: {r_txt}\n"
                            break
            except Exception:
                pass
            msg = f"[Autofixer · На мердж] {run['project_id']} · {run['task_key']}{type_suffix}\n{problem_line}{gate_note}{human}{pr_block}"
            if self._notify_once(flag, msg, apply=apply, merge_run_id=(rid if pr_map else "")):
                report["notifications"].append({
                    "type": "published",
                    "run_id": rid,
                    "project_id": run["project_id"],
                    "task_key": run["task_key"],
                    "branch": run["branch"],
                    "pr_urls": pr_map,
                })

        # 2c. Close superseded PRs from strictly older non-merged runs for tasks with a newer published/merged run.
        if self.hosting_factory is not None:
            latest_active_by_task: dict[tuple[str, str], dict[str, Any]] = {}
            for active_status in ("published", "merged"):
                for active_run in self.store.list_runs(status=active_status, limit=200):
                    a_pid = str(active_run.get("project_id") or "")
                    a_tk = str(active_run.get("task_key") or "")
                    if not a_pid or not a_tk:
                        continue
                    prev = latest_active_by_task.get((a_pid, a_tk))
                    if prev is None or str(active_run.get("updated_at") or "") > str(prev.get("updated_at") or ""):
                        latest_active_by_task[(a_pid, a_tk)] = active_run
            for (a_pid, a_tk), active_run in latest_active_by_task.items():
                a_prof = self.profiles.get(a_pid)
                if a_prof is None:
                    continue
                raw_keep = active_run.get("pr_urls")
                keep_set = {str(u).strip() for u in (raw_keep.values() if isinstance(raw_keep, dict) else ()) if str(u).strip()}
                a_status = str(active_run.get("status") or "")
                closed_res = close_superseded_prs_for_task(
                    store=self.store,
                    journal=self.journal,
                    profile=a_prof,
                    task_key=a_tk,
                    keep_pr_urls=keep_set,
                    hosting_factory=self.hosting_factory,
                    reason=f"Superseded by {a_status} run {str(active_run.get('branch') or active_run.get('run_id') or '')}",
                    apply=apply,
                    active_run_id=str(active_run.get("run_id") or ""),
                )
                for item in closed_res:
                    if item.get("status") == "error":
                        report["errors"].append(
                            f"close_superseded_pr:{a_pid}/{a_tk}/{item.get('repo')}: {item.get('error', '')}"
                        )
                    else:
                        report["closed_superseded_prs"].append(item)

        # 3b. Post-merge production verification, trust telemetry, circuit breaker, and auto-revert.
        for run in self.store.list_runs(status="merged", limit=200):
            if run.get("status") != "merged":
                continue
            pid = str(run.get("project_id") or "")
            prof = self.profiles.get(pid)
            if prof is None or not prof.autonomy.post_merge_check_cmd:
                continue
            merged_dt = _parse_iso(str(run.get("updated_at") or ""))
            if merged_dt is None:
                continue
            elapsed_min = (now - merged_dt).total_seconds() / 60.0
            if elapsed_min > 7 * 24 * 60:
                continue
            rid = str(run["run_id"])
            tk = str(run.get("task_key") or "")
            diff_files = sorted(
                {
                    ln[6:].strip()
                    for ln in str(run.get("diff_text") or "").splitlines()
                    if ln.startswith("+++ b/")
                }
            )
            for window_min in prof.autonomy.post_merge_check_delays_min:
                if elapsed_min < window_min:
                    continue
                check_flag = f"supervisor:post_merge:{rid}:{window_min}"
                if self.store.get_flag(check_flag) is not None:
                    continue
                pm_backoff_key = f"post_merge_backoff:{rid}:{window_min}"
                if is_backoff_active(self.store, pm_backoff_key, now=now):
                    continue
                if not apply:
                    report["post_merge_checks"].append(
                        {"project_id": pid, "task_key": tk, "run_id": rid, "window_min": window_min, "status": "due"}
                    )
                    continue
                payload = {
                    "project_id": pid,
                    "board_id": str(run.get("board_id") or ""),
                    "task_key": tk,
                    "task_title": str(run.get("task_title") or ""),
                    "run_id": rid,
                    "branch": str(run.get("branch") or ""),
                    "commits": run.get("repos") or {},
                    "pr_urls": run.get("pr_urls") or {},
                    "files": diff_files,
                    "merged_at": str(run.get("updated_at") or ""),
                    "window_min": window_min,
                }
                hook_res = run_external_check_hook(
                    prof.autonomy.post_merge_check_cmd,
                    payload,
                    timeout_s=prof.autonomy.stage_verify_timeout_s,
                )
                if not hook_res.ok and hook_res.infra_error:
                    if elapsed_min > window_min + 24 * 60:
                        self.store.set_flag(check_flag, "skipped_outage")
                        clear_backoff_flag(self.store, pm_backoff_key)
                        self.journal.emit(
                            str(uuid4()),
                            "post_merge_check",
                            "deferred",
                            {
                                "window_min": window_min,
                                "ok": False,
                                "infra_error": True,
                                "skipped_outage": True,
                                "summary": hook_res.summary,
                                "details": hook_res.details[:1000],
                                "timed_out": hook_res.timed_out,
                            },
                            project_id=pid,
                            run_id=rid,
                            task_key=tk,
                            task_version=int(run.get("task_version") or 1),
                        )
                        self._notify_once(
                            f"supervisor:post_merge_skipped:{rid}:{window_min}",
                            f"[Autofixer · Пост-проверка пропущена] {pid} · {tk}\n"
                            f"Прод-хост был недоступен более 24 ч для окна +{window_min} мин ({hook_res.summary}). "
                            "Авто-мердж не остановлен, откат не создавался.",
                            apply=True,
                        )
                        report["post_merge_checks"].append(
                            {
                                "project_id": pid,
                                "task_key": tk,
                                "run_id": rid,
                                "window_min": window_min,
                                "ok": False,
                                "infra_error": True,
                                "status": "skipped_outage",
                                "summary": hook_res.summary,
                            }
                        )
                    else:
                        record_backoff_failure(
                            self.store,
                            pm_backoff_key,
                            reason=hook_res.summary,
                            kind="transient_infra",
                            now=now,
                        )
                        self.journal.emit(
                            str(uuid4()),
                            "post_merge_check",
                            "deferred",
                            {
                                "window_min": window_min,
                                "ok": False,
                                "infra_error": True,
                                "summary": hook_res.summary,
                                "details": hook_res.details[:1000],
                                "timed_out": hook_res.timed_out,
                            },
                            project_id=pid,
                            run_id=rid,
                            task_key=tk,
                            task_version=int(run.get("task_version") or 1),
                        )
                        report["post_merge_checks"].append(
                            {
                                "project_id": pid,
                                "task_key": tk,
                                "run_id": rid,
                                "window_min": window_min,
                                "ok": False,
                                "infra_error": True,
                                "status": "deferred",
                                "summary": hook_res.summary,
                            }
                        )
                    continue

                clear_backoff_flag(self.store, pm_backoff_key)
                self.store.set_flag(check_flag, "ok" if hook_res.ok else "fail")
                revert_info: dict[str, Any] = {}
                rework_action = ""
                if not hook_res.ok:
                    self.store.set_flag(f"auto_merge_paused:{pid}", f"{tk}: {hook_res.summary}"[:240])
                    if prof.autonomy.auto_revert_on_post_merge_failure:
                        if (
                            self.store.get_flag(f"supervisor:revert_created:{rid}") is None
                            and self.store.get_flag(f"pending_revert:{rid}") is None
                        ):
                            try:
                                revert_info = create_revert_pr_chain(
                                    prof,
                                    run=run,
                                    reason=hook_res.summary,
                                    hosting_factory=self.hosting_factory,
                                )
                            except Exception as exc:
                                revert_info = {"ok": False, "errors": [redact_text(str(exc))[:200]]}
                            if revert_info.get("ok"):
                                self.store.set_flag(f"supervisor:revert_created:{rid}", "1")
                            else:
                                rev_errs = [str(e) for e in (revert_info.get("errors") or [])]
                                if not rev_errs or any(classify_error(text=e) == "transient_infra" for e in rev_errs):
                                    self.store.set_flag(
                                        f"pending_revert:{rid}",
                                        json.dumps(
                                            {
                                                "run_id": rid,
                                                "project_id": pid,
                                                "task_key": tk,
                                                "reason": hook_res.summary[:400],
                                            },
                                            ensure_ascii=False,
                                        ),
                                    )
                                    record_backoff_failure(
                                        self.store,
                                        f"delivery_backoff:revert:{rid}",
                                        reason="; ".join(rev_errs) or "revert failed",
                                        kind="transient_infra",
                                        now=now,
                                    )
                    # Bounded single auto-requeue for rework with the prod failure report attached to task_context.
                    requeue_flag = f"supervisor:post_merge_requeue:{pid}:{tk}"
                    bid = str(run.get("board_id") or prof.tracker.board_id)
                    prod_feedback = (
                        f"Пост-проверка прода (+{window_min} мин) выявила регрессию после мерджа: {hook_res.summary}"
                        + (f"\nДетали: {hook_res.details[:600]}" if hook_res.details else "")
                    )
                    if hasattr(self.store, "upsert_task_context"):
                        try:
                            prev_ctx = self.store.get_task_context(pid, tk) or {}
                            prev_handoff = str(prev_ctx.get("handoff_summary") or "").strip()
                            combined_handoff = (f"{prev_handoff}\n\n{prod_feedback}" if prev_handoff else prod_feedback)[:3000]
                            self.store.upsert_task_context(
                                pid,
                                tk,
                                handoff_summary=combined_handoff,
                            )
                        except Exception:
                            pass
                    if self.store.get_flag(requeue_flag) is None:
                        self.store.set_flag(requeue_flag, "1")
                        self.store.set_flag(f"rework_after_merge:{bid}:{tk}", rid)
                        rework_action = "requeued"
                        if hasattr(self.store, "set_internal_task_stage"):
                            self.store.set_internal_task_stage(bid, tk, "ready", project_id=pid)
                    else:
                        rework_action = "escalated"
                        if hasattr(self.store, "set_internal_task_stage"):
                            self.store.set_internal_task_stage(bid, tk, "needs_attention", project_id=pid)

                    type_suffix, problem_line = self._task_notification_context(run)
                    rev_prs = revert_info.get("pr_urls") if isinstance(revert_info.get("pr_urls"), dict) else {}
                    rev_block = (
                        "\nRevert PR:\n" + "\n".join(f"- {a}: {u}" for a, u in sorted(rev_prs.items()))
                        if rev_prs
                        else ""
                    )
                    rework_note = (
                        "\nЗадача возвращена в очередь на доработку с текстом ошибки."
                        if rework_action == "requeued"
                        else "\nЗадача переведена в «Требует внимания» (лимит автоповторов исчерпан)."
                    )
                    self._notify_once(
                        f"supervisor:post_merge_alert:{rid}:{window_min}",
                        f"[Autofixer · Ошибка в проде] {pid} · {tk}{type_suffix}\n"
                        f"{problem_line}"
                        f"Пост-проверка (+{window_min} мин) провалена: {hook_res.summary}\n"
                        f"Авто-мердж проекта «{pid}» поставлен на паузу.{rework_note}{rev_block}",
                        apply=True,
                    )
                self.journal.emit(
                    str(uuid4()),
                    "post_merge_check",
                    "confirmed" if hook_res.ok else "rejected",
                    {
                        "window_min": window_min,
                        "ok": hook_res.ok,
                        "summary": hook_res.summary,
                        "details": hook_res.details[:1000],
                        "timed_out": hook_res.timed_out,
                        **({"rework_action": rework_action} if rework_action else {}),
                        **({"revert": revert_info} if revert_info else {}),
                    },
                    project_id=pid,
                    run_id=rid,
                    task_key=tk,
                    task_version=int(run.get("task_version") or 1),
                )
                report["post_merge_checks"].append(
                    {
                        "project_id": pid,
                        "task_key": tk,
                        "run_id": rid,
                        "window_min": window_min,
                        "ok": hook_res.ok,
                        "summary": hook_res.summary,
                        **({"rework_action": rework_action} if rework_action else {}),
                        **({"revert": revert_info} if revert_info else {}),
                    }
                )

        # 3c. Retry pending auto-revert PRs that failed during a prior hosting/Git outage.
        if apply and hasattr(self.store, "list_flags_with_prefix"):
            for flag_key, raw_val in self.store.list_flags_with_prefix("pending_revert:"):
                try:
                    pdata = json.loads(raw_val)
                except Exception:
                    self.store.delete_flag(flag_key)
                    continue
                if not isinstance(pdata, dict):
                    self.store.delete_flag(flag_key)
                    continue
                p_rid = str(pdata.get("run_id") or flag_key[len("pending_revert:") :])
                p_pid = str(pdata.get("project_id") or "")
                p_tk = str(pdata.get("task_key") or "")
                p_reason = str(pdata.get("reason") or "")
                rev_backoff_key = f"delivery_backoff:revert:{p_rid}"
                if is_backoff_active(self.store, rev_backoff_key, now=now):
                    continue
                p_prof = self.profiles.get(p_pid)
                p_run = self.store.get_run(p_rid)
                if p_prof is None or p_run is None:
                    self.store.delete_flag(flag_key)
                    clear_backoff_flag(self.store, rev_backoff_key)
                    continue
                try:
                    rev_res = create_revert_pr_chain(
                        p_prof,
                        run=p_run,
                        reason=p_reason,
                        hosting_factory=self.hosting_factory,
                    )
                except Exception as exc:
                    rev_res = {"ok": False, "errors": [redact_text(str(exc))[:200]]}
                if rev_res.get("ok"):
                    self.store.delete_flag(flag_key)
                    self.store.set_flag(f"supervisor:revert_created:{p_rid}", "1")
                    clear_backoff_flag(self.store, rev_backoff_key)
                    self.journal.emit(
                        str(uuid4()),
                        "auto_revert",
                        "confirmed",
                        {"revert": rev_res, "reason": p_reason, "recovered": True},
                        project_id=p_pid,
                        run_id=p_rid,
                        task_key=p_tk,
                        task_version=int(p_run.get("task_version") or 1),
                    )
                    report["pending_reverts"].append(
                        {"run_id": p_rid, "project_id": p_pid, "task_key": p_tk, "ok": True, "revert": rev_res}
                    )
                else:
                    rev_errs = [str(e) for e in (rev_res.get("errors") or [])]
                    record_backoff_failure(
                        self.store,
                        rev_backoff_key,
                        reason="; ".join(rev_errs) or "revert retry failed",
                        kind="transient_infra",
                        now=now,
                    )
                    report["pending_reverts"].append(
                        {"run_id": p_rid, "project_id": p_pid, "task_key": p_tk, "ok": False, "errors": rev_errs}
                    )

        # 3d. Post-merge production browser UI verification (path-gated, soft-mode default, auth-aware).
        for run in self.store.list_runs(status="merged", limit=200):
            if run.get("status") != "merged":
                continue
            pid = str(run.get("project_id") or "")
            prof = self.profiles.get(pid)
            if prof is None or not prof.autonomy.ui_post_merge_cmd or not prof.autonomy.ui_path_patterns:
                continue
            merged_dt = _parse_iso(str(run.get("updated_at") or ""))
            if merged_dt is None:
                continue
            elapsed_min = (now - merged_dt).total_seconds() / 60.0
            if elapsed_min > 7 * 24 * 60 or elapsed_min < prof.autonomy.ui_post_merge_delay_min:
                continue
            rid = str(run["run_id"])
            tk = str(run.get("task_key") or "")
            diff_files = sorted(
                {
                    ln[6:].strip()
                    for ln in str(run.get("diff_text") or "").splitlines()
                    if ln.startswith("+++ b/") and ln[6:].strip() != "/dev/null"
                }
            )
            ui_files = (
                match_ui_files(diff_files, prof.autonomy.ui_path_patterns)
                if diff_files
                else match_ui_files(_patch_from_run(prof, run).files_by_repo, prof.autonomy.ui_path_patterns)
            )
            if not ui_files:
                continue
            ui_check_flag = f"supervisor:ui_post_merge:{rid}"
            if self.store.get_flag(ui_check_flag) is not None:
                continue
            if not prof.autonomy.ui_post_merge_always:
                run_evs = self.store.list_events(run_id=rid, limit=50)
                covered = any(
                    ev.get("stage") == "ui_stage_verify"
                    and ev.get("state") == "confirmed"
                    and not bool((ev.get("details") or {}).get("skipped"))
                    for ev in run_evs
                )
                if covered:
                    if apply:
                        self.store.set_flag(ui_check_flag, "covered_by_staging")
                    continue
            ui_backoff_key = f"ui_post_merge_backoff:{rid}"
            if is_backoff_active(self.store, ui_backoff_key, now=now):
                continue
            if not apply:
                report["ui_post_merge_checks"].append(
                    {"project_id": pid, "task_key": tk, "run_id": rid, "ui_files": ui_files, "status": "due"}
                )
                continue

            ui_artifacts_base = self.state_dir if self.state_dir is not None else self.store.db_path.parent
            screenshots_dir = ui_artifacts_base / "ui-artifacts" / rid
            screenshots_dir.mkdir(parents=True, exist_ok=True)
            bid = str(run.get("board_id") or prof.tracker.board_id)
            it_row = (
                self.store.get_internal_task(bid, tk)
                if (bid and tk and hasattr(self.store, "get_internal_task"))
                else None
            )
            ui_payload = {
                "project_id": pid,
                "board_id": bid,
                "task_key": tk,
                "task_title": str(run.get("task_title") or (it_row.get("title") if it_row else "") or ""),
                "task_description": redact_text(str((it_row.get("description") if it_row else "") or ""))[:4000],
                "summary": redact_text(str(run.get("summary") or ""))[:1000],
                "run_id": rid,
                "branch": str(run.get("branch") or ""),
                "commits": run.get("repos") or {},
                "pr_urls": run.get("pr_urls") or {},
                "files": diff_files,
                "ui_files": ui_files,
                "unified_diff": str(run.get("diff_text") or ""),
                "merged_at": str(run.get("updated_at") or ""),
                "screenshots_dir": str(screenshots_dir),
            }
            hook_res = run_external_check_hook(
                prof.autonomy.ui_post_merge_cmd,
                ui_payload,
                timeout_s=prof.autonomy.ui_verify_timeout_s,
                screenshots_dir=screenshots_dir,
            )
            if not hook_res.screenshots:
                try:
                    if screenshots_dir.is_dir() and not any(screenshots_dir.iterdir()):
                        screenshots_dir.rmdir()
                except OSError:
                    pass

            if not hook_res.ok and (hook_res.auth_expired or hook_res.infra_error):
                if hook_res.auth_expired:
                    self.store.set_flag(f"outage_alert:ui_auth:{pid}", redact_text(hook_res.summary)[:240])
                    self._notify_once(
                        f"supervisor:notified:ui_auth:{pid}",
                        f"[Autofixer · UI авторизация] {pid}\n"
                        f"Браузерная сессия для UI-проверки истекла ({hook_res.summary}).\n"
                        "Обновите куку/сессию; авто-мердж не остановлен, откат не создавался.",
                        apply=True,
                    )
                if elapsed_min > prof.autonomy.ui_post_merge_delay_min + 24 * 60:
                    self.store.set_flag(ui_check_flag, "skipped_outage")
                    clear_backoff_flag(self.store, ui_backoff_key)
                    self.journal.emit(
                        str(uuid4()),
                        "ui_post_merge",
                        "deferred",
                        {
                            "ok": False,
                            "infra_error": True,
                            "auth_expired": hook_res.auth_expired,
                            "skipped_outage": True,
                            "summary": hook_res.summary,
                            "details": hook_res.details[:1000],
                            "timed_out": hook_res.timed_out,
                        },
                        project_id=pid,
                        run_id=rid,
                        task_key=tk,
                        task_version=int(run.get("task_version") or 1),
                    )
                    report["ui_post_merge_checks"].append(
                        {
                            "project_id": pid,
                            "task_key": tk,
                            "run_id": rid,
                            "ok": False,
                            "infra_error": True,
                            "auth_expired": hook_res.auth_expired,
                            "status": "skipped_outage",
                            "summary": hook_res.summary,
                        }
                    )
                else:
                    record_backoff_failure(
                        self.store,
                        ui_backoff_key,
                        reason=hook_res.summary,
                        kind=("auth_expired" if hook_res.auth_expired else "transient_infra"),
                        now=now,
                    )
                    self.journal.emit(
                        str(uuid4()),
                        "ui_post_merge",
                        "deferred",
                        {
                            "ok": False,
                            "infra_error": True,
                            "auth_expired": hook_res.auth_expired,
                            "summary": hook_res.summary,
                            "details": hook_res.details[:1000],
                            "timed_out": hook_res.timed_out,
                        },
                        project_id=pid,
                        run_id=rid,
                        task_key=tk,
                        task_version=int(run.get("task_version") or 1),
                    )
                    report["ui_post_merge_checks"].append(
                        {
                            "project_id": pid,
                            "task_key": tk,
                            "run_id": rid,
                            "ok": False,
                            "infra_error": True,
                            "auth_expired": hook_res.auth_expired,
                            "status": "deferred",
                            "summary": hook_res.summary,
                        }
                    )
                continue

            clear_backoff_flag(self.store, ui_backoff_key)
            if hook_res.ok:
                self.store.delete_flag(f"outage_alert:ui_auth:{pid}")
                self.store.delete_flag(f"supervisor:notified:ui_auth:{pid}")
                self.store.set_flag(ui_check_flag, "skipped" if hook_res.skipped else "ok")
                self.journal.emit(
                    str(uuid4()),
                    "ui_post_merge",
                    "info" if hook_res.skipped else "confirmed",
                    {
                        "ok": True,
                        "skipped": hook_res.skipped,
                        "summary": hook_res.summary,
                        "details": hook_res.details[:1000],
                        "screenshots": list(hook_res.screenshots),
                        "ui_files": ui_files,
                    },
                    project_id=pid,
                    run_id=rid,
                    task_key=tk,
                    task_version=int(run.get("task_version") or 1),
                )
                report["ui_post_merge_checks"].append(
                    {
                        "project_id": pid,
                        "task_key": tk,
                        "run_id": rid,
                        "ok": True,
                        "skipped": hook_res.skipped,
                        "summary": hook_res.summary,
                        "screenshots": list(hook_res.screenshots),
                    }
                )
                continue

            # Genuine UI regression on production
            revert_info_ui: dict[str, Any] = {}
            if prof.autonomy.ui_post_merge_hard_gate:
                self.store.set_flag(f"auto_merge_paused:{pid}", f"{tk}: UI: {hook_res.summary}"[:240])
                if prof.autonomy.auto_revert_on_post_merge_failure:
                    if (
                        self.store.get_flag(f"supervisor:revert_created:{rid}") is None
                        and self.store.get_flag(f"pending_revert:{rid}") is None
                    ):
                        try:
                            revert_info_ui = create_revert_pr_chain(
                                prof,
                                run=run,
                                reason=f"UI: {hook_res.summary}",
                                hosting_factory=self.hosting_factory,
                            )
                        except Exception as exc:
                            revert_info_ui = {"ok": False, "errors": [redact_text(str(exc))[:200]]}
                        if revert_info_ui.get("ok"):
                            self.store.set_flag(f"supervisor:revert_created:{rid}", "1")
                        else:
                            rev_errs = [str(e) for e in (revert_info_ui.get("errors") or [])]
                            if not rev_errs or any(classify_error(text=e) == "transient_infra" for e in rev_errs):
                                self.store.set_flag(
                                    f"pending_revert:{rid}",
                                    json.dumps(
                                        {
                                            "run_id": rid,
                                            "project_id": pid,
                                            "task_key": tk,
                                            "reason": f"UI: {hook_res.summary}"[:400],
                                        },
                                        ensure_ascii=False,
                                    ),
                                )
                                record_backoff_failure(
                                    self.store,
                                    f"delivery_backoff:revert:{rid}",
                                    reason="; ".join(rev_errs) or "revert failed",
                                    kind="transient_infra",
                                    now=now,
                                )

            ui_requeue_flag = f"supervisor:ui_post_merge_requeue:{pid}:{tk}"
            ui_feedback = (
                f"Пост-мердж UI-проверка прода выявила ошибку интерфейса: {hook_res.summary}"
                + (f"\nДетали: {hook_res.details[:600]}" if hook_res.details else "")
            )
            if hasattr(self.store, "upsert_task_context"):
                try:
                    prev_ctx = self.store.get_task_context(pid, tk) or {}
                    prev_handoff = str(prev_ctx.get("handoff_summary") or "").strip()
                    combined_handoff = (f"{prev_handoff}\n\n{ui_feedback}" if prev_handoff else ui_feedback)[:3000]
                    self.store.upsert_task_context(pid, tk, handoff_summary=combined_handoff)
                except Exception:
                    pass
            if self.store.get_flag(ui_requeue_flag) is None:
                self.store.set_flag(ui_requeue_flag, "1")
                self.store.set_flag(f"rework_after_merge:{bid}:{tk}", rid)
                ui_rework_action = "requeued"
                if hasattr(self.store, "set_internal_task_stage"):
                    self.store.set_internal_task_stage(bid, tk, "ready", project_id=pid)
            else:
                ui_rework_action = "escalated"
                if hasattr(self.store, "set_internal_task_stage"):
                    self.store.set_internal_task_stage(bid, tk, "needs_attention", project_id=pid)

            # Persist UI failure verdict BEFORE Telegram notification so delivery errors never lose the event.
            self.journal.emit(
                str(uuid4()),
                "ui_post_merge",
                "rejected",
                {
                    "ok": False,
                    "summary": hook_res.summary,
                    "details": hook_res.details[:1000],
                    "screenshots": list(hook_res.screenshots),
                    "ui_files": ui_files,
                    "hard_gate": prof.autonomy.ui_post_merge_hard_gate,
                    "rework_action": ui_rework_action,
                    **({"revert": revert_info_ui} if revert_info_ui else {}),
                },
                project_id=pid,
                run_id=rid,
                task_key=tk,
                task_version=int(run.get("task_version") or 1),
            )
            self.store.set_flag(ui_check_flag, "fail")

            type_suffix, problem_line = self._task_notification_context(run)
            rev_prs_ui = revert_info_ui.get("pr_urls") if isinstance(revert_info_ui.get("pr_urls"), dict) else {}
            rev_block_ui = (
                "\nRevert PR:\n" + "\n".join(f"- {a}: {u}" for a, u in sorted(rev_prs_ui.items()))
                if rev_prs_ui
                else ""
            )
            gate_note_ui = (
                f"Авто-мердж проекта «{pid}» поставлен на паузу."
                if prof.autonomy.ui_post_merge_hard_gate
                else "Мягкий режим: авто-мердж не остановлен, откат не создавался."
            )
            rework_note_ui = (
                "\nЗадача возвращена в очередь на доработку с текстом ошибки."
                if ui_rework_action == "requeued"
                else "\nЗадача переведена в «Требует внимания» (лимит автоповторов исчерпан)."
            )
            alert_flag_ui = f"supervisor:ui_post_merge_alert:{rid}"
            caption_ui = redact_text(
                f"[Autofixer · UI ошибка в проде] {pid} · {tk}{type_suffix}\n"
                f"{problem_line}"
                f"UI-проверка провалена: {hook_res.summary}\n"
                f"{gate_note_ui}{rework_note_ui}{rev_block_ui}"
            )
            if self.store.get_flag(alert_flag_ui) is None:
                sent_ok = False
                if hook_res.screenshots and self.notify_photo_fn is not None:
                    first_shot = screenshots_dir / hook_res.screenshots[0]
                    if first_shot.is_file() and not first_shot.is_symlink():
                        try:
                            self.notify_photo_fn(first_shot, caption_ui)
                            sent_ok = True
                        except Exception as exc:
                            report["errors"].append(f"ui_notify_photo:{rid}: {redact_text(str(exc))[:180]}")
                if not sent_ok and self.notify_fn is not None:
                    try:
                        self.notify_fn(caption_ui)
                        sent_ok = True
                    except Exception as exc:
                        report["errors"].append(f"ui_notify_text:{rid}: {redact_text(str(exc))[:180]}")
                if sent_ok or (self.notify_photo_fn is None and self.notify_fn is None):
                    self.store.set_flag(alert_flag_ui, "1")

            report["ui_post_merge_checks"].append(
                {
                    "project_id": pid,
                    "task_key": tk,
                    "run_id": rid,
                    "ok": False,
                    "summary": hook_res.summary,
                    "screenshots": list(hook_res.screenshots),
                    "hard_gate": prof.autonomy.ui_post_merge_hard_gate,
                    "rework_action": ui_rework_action,
                    **({"revert": revert_info_ui} if revert_info_ui else {}),
                }
            )

        # 4. Cleanup persistent ticket workspaces, expired /tmp orphans, and stale Git worktrees.
        if apply:
            report["cleanup"] = self._cleanup_workspaces_and_orphans(now, aggressive_disk=False, prune_git_worktrees=True)

        return report

    def _finalize_merged_run(
        self,
        *,
        prof: ProjectProfile,
        run: dict[str, Any],
        pr_map: dict[str, str],
        auto_sync_result: dict[str, Any] | None,
        report: dict[str, Any],
        event_details: dict[str, Any],
        summary_prefix: str = "",
    ) -> None:
        pid = str(run["project_id"])
        tk = str(run["task_key"])
        raw_summary = str(run.get("summary") or "")
        final_summary = (
            f"{summary_prefix}{raw_summary}"
            if summary_prefix and not raw_summary.startswith(summary_prefix)
            else raw_summary
        )
        self.store.upsert_run(
            run_id=run["run_id"],
            project_id=pid,
            board_id=run["board_id"],
            task_key=tk,
            task_version=run["task_version"],
            work_type=run["work_type"],
            complexity=run["complexity"],
            status="merged",
            branch=run["branch"],
            repos=run.get("repos") or {},
            pr_urls=pr_map,
            diff_text=run.get("diff_text") or "",
            summary=final_summary,
            task_title=run.get("task_title") or "",
            ticket_url=run.get("ticket_url") or "",
            sprint_id=run.get("sprint_id") or "",
            tokens_used=int(run.get("tokens_used", 0)),
            cost_usd=float(run.get("cost_usd", 0.0)),
            is_backlog=bool(run.get("is_backlog", False)),
        )
        run_bid = str(run.get("board_id") or prof.tracker.board_id)
        if hasattr(self.store, "set_internal_task_stage"):
            self.store.set_internal_task_stage(run_bid, tk, "done", project_id=pid, board_status=prof.tracker.done)
        tracker = self.trackers_by_board.get(run_bid) or self.trackers_by_board.get(prof.tracker.board_id)
        if tracker is not None and prof.tracker.done:
            done_col = (
                tracker.resolve_column_for_stage("done")
                if hasattr(tracker, "resolve_column_for_stage")
                else prof.tracker.done
            ) or prof.tracker.done
            moved_done = safe_transition(
                self.store,
                tracker,
                project_id=pid,
                board_id=run_bid,
                task=None,
                task_key=tk,
                target_column=done_col,
                idempotency_key=f"supervisor-merged-done-{run['run_id']}",
            )
            if moved_done and hasattr(self.store, "sync_task_board_state"):
                self.store.sync_task_board_state(pid, tk, board_status=done_col)
        if hasattr(self.store, "delete_task_context"):
            cleanup_task_workspace_dir(self.store.delete_task_context(pid, tk))
        if self.hosting_factory is not None:
            closed_after_merge = close_superseded_prs_for_task(
                store=self.store,
                journal=self.journal,
                profile=prof,
                task_key=tk,
                keep_pr_urls=set(pr_map.values()),
                hosting_factory=self.hosting_factory,
                reason=f"Superseded by merged branch {run['branch']}",
                apply=True,
                active_run_id=str(run["run_id"]),
            )
            for item in closed_after_merge:
                if item.get("status") != "error":
                    report["closed_superseded_prs"].append(item)
        if (
            prof.mode == "self_repair"
            and self.runtime_deploy_hook is not None
            and not (auto_sync_result and auto_sync_result.get("ok"))
        ):
            try:
                raw_res = self.runtime_deploy_hook(pid, tk)
                dep_res = dict(raw_res) if isinstance(raw_res, dict) else {"ok": bool(raw_res)}
            except Exception as exc:
                dep_res = {"ok": False, "status": "failed", "error": redact_text(str(exc))[:300]}
            report["runtime_deploy"].append({"project_id": pid, "task_key": tk, **dep_res})
            if not dep_res.get("ok"):
                report["errors"].append(f"runtime_deploy:{pid}/{tk}: {dep_res.get('error', 'failed')}")
        self.journal.emit(
            str(uuid4()),
            "pr_merged",
            "confirmed",
            event_details,
            project_id=pid,
            run_id=run["run_id"],
            task_key=tk,
            task_version=run["task_version"],
        )
