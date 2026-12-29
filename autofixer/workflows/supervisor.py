"""Compact autonomous background supervisor: outbox replay, stale run recovery, PR merge/conflict sync, runtime sync, and alerts."""
from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any, Callable
from uuid import uuid4

from ..core.budgets import BudgetManager
from ..core.models import ProjectProfile
from ..core.security import redact_text
from ..core.summary import format_approval_summary, format_run_summary
from ..observability.journal import EventJournal
from ..observability.store import StateStore
from ..trackers.base import TrackerAdapter
from ..trackers.outbox import flush_tracker_outbox, safe_post_comment, safe_transition
from ..vcs.publish import check_merge_conflicts
from .stages import cleanup_task_workspace_dir

DONE_STATUSES = frozenset({"done", "closed", "resolved", "готово", "закрыта", "закрыт", "выполнено"})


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
        notify_approval_fn: Callable[[str, str], None] | None = None,
        notify_merge_fn: Callable[[str, str], None] | None = None,
        is_run_active_fn: Callable[[dict[str, Any]], bool] | None = None,
        runtime_deploy_hook: Callable[[str, str], dict[str, Any]] | None = None,
        auto_runtime_deploy_hook: Callable[[], dict[str, Any]] | None = None,
    ):
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.profiles = {p.id: p for p in profiles}
        self.trackers_by_board = trackers_by_board
        self.notify_fn = notify_fn
        self.notify_approval_fn = notify_approval_fn
        self.notify_merge_fn = notify_merge_fn
        self.is_run_active_fn = is_run_active_fn
        self.runtime_deploy_hook = runtime_deploy_hook
        self.auto_runtime_deploy_hook = auto_runtime_deploy_hook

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

    def sweep(
        self,
        *,
        apply: bool = False,
        stale_run_minutes: int = 45,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        report: dict[str, Any] = {
            "apply": apply,
            "global_paused": self.budgets.is_paused(None),
            "outbox": {},
            "stale_runs": [],
            "merged_prs": [],
            "pr_conflicts": [],
            "runtime_deploy": [],
            "notifications": [],
            "errors": [],
        }

        # 0. Replay queued outbound tracker ops once boards are reachable again.
        if apply and self.trackers_by_board:
            report["outbox"] = flush_tracker_outbox(self.store, self.trackers_by_board, journal=self.journal)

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
            item = {
                "run_id": run["run_id"],
                "project_id": run["project_id"],
                "task_key": run["task_key"],
                "age_min": age_min,
                "reason": stale_reason,
            }
            report["stale_runs"].append(item)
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
            raw_prs = run.get("pr_urls")
            pr_map = raw_prs if isinstance(raw_prs, dict) and raw_prs else {}
            if not pr_map or prof is None:
                continue

            checks = []
            for alias in sorted(pr_map):
                repo_cfg = prof.repos.get(alias)
                if repo_cfg is None:
                    continue
                try:
                    checks.append(check_merge_conflicts(repo_cfg, str(run["branch"]), fetch=apply))
                except Exception as exc:
                    report["errors"].append(f"pr_conflict_check:{pid}/{tk}/{alias}: {redact_text(str(exc))[:180]}")

            if not checks:
                continue

            if len(checks) == len(pr_map) and all(c.already_merged for c in checks):
                entry = {"run_id": run["run_id"], "project_id": pid, "task_key": tk, "branch": run["branch"]}
                report["merged_prs"].append(entry)
                if apply:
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
                        summary=run.get("summary") or "",
                        tokens_used=int(run.get("tokens_used", 0)),
                        cost_usd=float(run.get("cost_usd", 0.0)),
                        is_backlog=bool(run.get("is_backlog", False)),
                    )
                    tracker = self.trackers_by_board.get(prof.tracker.board_id)
                    if tracker is not None and prof.tracker.done:
                        pr_lines = "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_map.items()))
                        safe_post_comment(
                            self.store,
                            tracker,
                            project_id=pid,
                            board_id=prof.tracker.board_id,
                            task_key=tk,
                            body=f"Все PR по задаче уже смерджены:\n{pr_lines}\nПеревожу задачу в «{prof.tracker.done}».",
                            idempotency_key=f"supervisor-merged-comment-{run['run_id']}",
                        )
                        moved_done = safe_transition(
                            self.store,
                            tracker,
                            project_id=pid,
                            board_id=prof.tracker.board_id,
                            task=None,
                            task_key=tk,
                            target_column=prof.tracker.done,
                            idempotency_key=f"supervisor-merged-done-{run['run_id']}",
                        )
                        if moved_done and hasattr(self.store, "sync_task_board_state"):
                            self.store.sync_task_board_state(pid, tk, board_status=prof.tracker.done)
                    if hasattr(self.store, "delete_task_context"):
                        cleanup_task_workspace_dir(self.store.delete_task_context(pid, tk))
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
                        {"branch": run["branch"], "pr_urls": pr_map},
                        project_id=pid,
                        run_id=run["run_id"],
                        task_key=tk,
                        task_version=run["task_version"],
                    )
                continue

            conflicted = [c for c in checks if c.has_conflicts]
            if not conflicted:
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
                tracker = self.trackers_by_board.get(prof.tracker.board_id)
                moved_back = False
                if tracker is not None:
                    comment = (
                        f"Обнаружен конфликт ветки {run['branch']} со свежей целевой веткой:\n"
                        + "\n".join(conflict_lines)
                        + f"\nВозвращаю задачу в «{prof.tracker.todo}» для автоматического разрешения."
                    )
                    posted = safe_post_comment(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task_key=tk,
                        body=redact_text(comment),
                        idempotency_key=f"supervisor-pr-conflict-comment-{run['run_id']}-{target_sig}",
                    )
                    moved = safe_transition(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task=None,
                        task_key=tk,
                        target_column=prof.tracker.todo,
                        idempotency_key=f"supervisor-pr-conflict-move-{run['run_id']}-{target_sig}",
                    )
                    moved_back = posted and moved
                    if moved and hasattr(self.store, "sync_task_board_state"):
                        self.store.sync_task_board_state(pid, tk, board_status=prof.tracker.todo)
                    if hasattr(self.store, "get_task_queue_control") and hasattr(self.store, "upsert_task_queue_control"):
                        existing_ctrl = self.store.get_task_queue_control(prof.tracker.board_id, tk)
                        if not (existing_ctrl and existing_ctrl.get("held")):
                            cur_prio = int(existing_ctrl.get("priority") or 0) if existing_ctrl else 0
                            self.store.upsert_task_queue_control(
                                board_id=prof.tracker.board_id,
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
                self._notify_once(
                    flag,
                    f"[Autofixer · Конфликт PR] {pid} · {tk}\n"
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
            flag = f"supervisor:notified:published:{rid}"
            human = format_run_summary(run)
            raw_prs = run.get("pr_urls")
            pr_map = raw_prs if isinstance(raw_prs, dict) else {}
            pr_block = (
                "\nPR:\n" + "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_map.items()))
                if pr_map and "PR:" not in human
                else ""
            )
            msg = f"[Autofixer · На мердж] {run['project_id']} · {run['task_key']}\n{human}{pr_block}"
            if self._notify_once(flag, msg, apply=apply, merge_run_id=(rid if pr_map else "")):
                report["notifications"].append({
                    "type": "published",
                    "run_id": rid,
                    "project_id": run["project_id"],
                    "task_key": run["task_key"],
                    "branch": run["branch"],
                    "pr_urls": pr_map,
                })

        # 4. Cleanup persistent ticket workspaces & sessions for completed or stale (>14d) tasks.
        if apply and hasattr(self.store, "list_task_contexts"):
            cutoff_ts = now.timestamp() - 14 * 86400
            for tctx in self.store.list_task_contexts():
                t_pid = str(tctx.get("project_id") or "")
                t_key = str(tctx.get("task_key") or "")
                if not t_pid or not t_key:
                    continue
                latest_runs = self.store.list_runs_for_task(t_pid, t_key, limit=1)
                latest_st = str(latest_runs[0].get("status") or "").lower() if latest_runs else ""
                is_done = latest_st in DONE_STATUSES or latest_st in ("done", "merged", "already_done", "obsolete", "closed_externally")
                is_old = False
                upd_iso = str(tctx.get("updated_at") or "")
                if upd_iso:
                    upd_dt = _parse_iso(upd_iso)
                    if upd_dt is not None:
                        is_old = upd_dt.timestamp() < cutoff_ts
                if is_done or is_old:
                    cleanup_task_workspace_dir(self.store.delete_task_context(t_pid, t_key))

        return report
