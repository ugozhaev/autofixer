"""Autonomous supervisor over local runtime state: stale-run recovery, MCP follow-ups, dependency unblocking, self-repair intake, and Level-2 alerts."""
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import re
import time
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
from ..vcs.hosting.base import is_competing_pr_branches
from ..vcs.publish import check_merge_conflicts
from .investigator import IncidentDiagnosis, IncidentInvestigator

DONE_STATUSES = frozenset({"done", "closed", "resolved", "completed", "merged", "готово", "выполнено", "закрыто"})
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX24_RE = re.compile(r"\b[0-9a-f]{24}\b", re.I)
_TASK_KEY_RE = re.compile(r"\b[A-Z]{2,12}-\d+\b")
_NUM_RE = re.compile(r"\b\d+\b")
_WS_RE = re.compile(r"\s+")


def _parse_iso(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def normalize_failure_signature(stage: str, error: str) -> str:
    """Collapse variable IDs/numbers so identical engine failure classes group together."""
    clean = redact_text(error.strip())
    if "timed out after" in clean:
        clean = "author container timed out"
    elif "disallowed shell command" in clean:
        clean = "disallowed shell command from agent"
    elif "stale" in clean and "context hash" in clean:
        clean = "stale context hash"
    else:
        clean = _UUID_RE.sub("<uuid>", clean)
        clean = _HEX24_RE.sub("<oid>", clean)
        clean = _TASK_KEY_RE.sub("<task>", clean)
        clean = _NUM_RE.sub("<n>", clean)
        clean = _WS_RE.sub(" ", clean)[:140]
    return f"{stage}:{clean}"


class SupervisorEngine:
    """Deterministic autonomy coordinator separating Level-1 auto actions from Level-2 human escalations."""

    def __init__(
        self,
        *,
        store: StateStore,
        journal: EventJournal,
        budgets: BudgetManager,
        profiles: list[ProjectProfile],
        trackers_by_board: dict[str, TrackerAdapter],
        intake_handler: Callable[..., dict[str, Any]] | None = None,
        notify_fn: Callable[[str], None] | None = None,
        notify_approval_fn: Callable[[str, str], None] | None = None,
        notify_merge_fn: Callable[[str, str], None] | None = None,
        investigator: IncidentInvestigator | None = None,
        is_run_active_fn: Callable[[dict[str, Any]], bool] | None = None,
        hosting_factory: Callable[[str], Any] | None = None,
        runtime_deploy_hook: Callable[[str, str], dict[str, Any]] | None = None,
        auto_runtime_deploy_hook: Callable[[], dict[str, Any]] | None = None,
    ):
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.profiles = {p.id: p for p in profiles}
        self.trackers_by_board = trackers_by_board
        self.intake_handler = intake_handler
        self.notify_fn = notify_fn
        self.notify_approval_fn = notify_approval_fn
        self.notify_merge_fn = notify_merge_fn
        self.investigator = investigator
        self.is_run_active_fn = is_run_active_fn
        self.hosting_factory = hosting_factory
        self.runtime_deploy_hook = runtime_deploy_hook
        self.auto_runtime_deploy_hook = auto_runtime_deploy_hook

    def _invoke_intake(
        self,
        *,
        project_id: str,
        text: str,
        task_type: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        assert self.intake_handler is not None
        sig = inspect.signature(self.intake_handler)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if accepts_var_kw or "task_type" in params:
            kwargs["task_type"] = task_type
        if accepts_var_kw or "idempotency_key" in params:
            kwargs["idempotency_key"] = idempotency_key
        return self.intake_handler("supervisor", "supervisor", project_id, text, **kwargs)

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
        failure_threshold: int = 2,
        lookback_hours: int = 24,
        max_self_repair_per_day: int | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        report: dict[str, Any] = {
            "apply": apply,
            "global_paused": self.budgets.is_paused(None),
            "outbox": {},
            "stale_runs": [],
            "mcp_followups": [],
            "merged_prs": [],
            "pr_conflicts": [],
            "runtime_deploy": [],
            "unblocked_tasks": [],
            "self_repair_tickets": [],
            "notifications": [],
            "errors": [],
        }

        # 0. Replay queued outbound tracker ops once boards are reachable again.
        if apply and self.trackers_by_board:
            report["outbox"] = flush_tracker_outbox(self.store, self.trackers_by_board, journal=self.journal)

        # 0b. Opt-in periodic remote branch auto-sync for clean runtime checkout.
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
            if run.get("status") != "running":
                continue
            last_activity = _parse_iso(str(run.get("updated_at", "")))
            run_events = self.store.list_events(run_id=str(run["run_id"]), limit=5)
            for ev in run_events:
                ev_dt = _parse_iso(str(ev.get("occurred_at", "")))
                if ev_dt is not None and (last_activity is None or ev_dt > last_activity):
                    last_activity = ev_dt
            if last_activity is None:
                continue

            if self.is_run_active_fn is not None:
                try:
                    if self.is_run_active_fn(run):
                        # A live worker process holds the exclusive lease — never kill an active run on wall time.
                        continue
                except Exception:
                    pass
                # No live worker holds the lease: recover promptly after a short 2-min startup/shutdown grace window.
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

        # 1b. Auto-resolve stale intermediate approvals when project has skip_intermediate_approvals enabled.
        _AUTO_CLEAR_APPROVAL_KINDS = frozenset(
            {"triage_confirm", "audit_confirm", "feature_plan", "plan_review_rejected"}
        )
        if not self.budgets.is_paused(None):
            for ap in self.store.list_approvals(status="pending"):
                kind = str(ap.get("kind") or "")
                if kind not in _AUTO_CLEAR_APPROVAL_KINDS:
                    continue
                pid = str(ap.get("project_id") or "")
                prof = self.profiles.get(pid)
                if prof is None or not prof.autonomy.skip_intermediate_approvals:
                    continue
                payload = ap.get("payload") or {}
                tk = str(payload.get("task_key") or "").strip()
                entry_ap = {
                    "project_id": pid,
                    "task_key": tk,
                    "approval_id": ap["approval_id"],
                    "kind": kind,
                    "action": "auto_clear_intermediate_approval",
                }
                if apply:
                    self.store.decide_approval(
                        ap["approval_id"],
                        "approved",
                        "supervisor:skip_intermediate_approvals",
                    )
                    ap_run = self.store.get_run(ap["run_id"])
                    if ap_run is not None and ap_run.get("status") == "awaiting_approval":
                        self.store.upsert_run(
                            run_id=ap_run["run_id"],
                            project_id=ap_run["project_id"],
                            board_id=ap_run["board_id"],
                            task_key=ap_run["task_key"],
                            task_version=ap_run["task_version"],
                            work_type=ap_run["work_type"],
                            complexity=ap_run["complexity"],
                            status="approved",
                            summary=f"Auto-approved intermediate {kind} by supervisor (skip_intermediate_approvals)",
                            tokens_used=int(ap_run.get("tokens_used", 0)),
                            cost_usd=float(ap_run.get("cost_usd", 0.0)),
                            is_backlog=bool(ap_run.get("is_backlog", False)),
                        )
                    tracker = self.trackers_by_board.get(prof.tracker.board_id)
                    if tk and tracker is not None:
                        try:
                            cur_task = tracker.get_task(tk)
                            terminal_or_ready = {
                                c.lower()
                                for c in (prof.tracker.todo, prof.tracker.done, prof.tracker.review)
                                if c
                            }
                            if str(cur_task.status or "").strip().lower() not in terminal_or_ready:
                                safe_transition(
                                    self.store,
                                    tracker,
                                    project_id=pid,
                                    board_id=prof.tracker.board_id,
                                    task=cur_task,
                                    task_key=tk,
                                    target_column=prof.tracker.todo,
                                    idempotency_key=f"supervisor-clear-ap-{ap['approval_id']}",
                                )
                                entry_ap["moved_to"] = prof.tracker.todo
                        except Exception as exc:
                            report["errors"].append(f"clear_ap:{tk}: {redact_text(str(exc))}")
                    self.journal.emit(
                        str(uuid4()),
                        "supervisor_unblock",
                        "confirmed",
                        entry_ap,
                        project_id=pid,
                        task_key=tk,
                    )
                report["unblocked_tasks"].append(entry_ap)

        # 2. Level-1 auto follow-up for read-only MCP capability gaps (consolidated per project).
        if not self.budgets.is_paused(None) and self.intake_handler is not None:
            pending_mcp_by_project: dict[str, list[dict[str, Any]]] = {}
            for ap in self.store.list_approvals(status="pending"):
                if ap.get("kind") != "mcp_capability_needed":
                    continue
                pid = str(ap.get("project_id", ""))
                prof = self.profiles.get(pid)
                if prof is not None and prof.autonomy.auto_mcp_readonly:
                    pending_mcp_by_project.setdefault(pid, []).append(ap)

            for pid, approvals in pending_mcp_by_project.items():
                prof = self.profiles[pid]
                existing_deps = [
                    d for d in self.store.list_dependencies(status="waiting", project_id=pid)
                    if d.get("reason") == "mcp_capability_needed"
                ]
                # Never cascade unrelated tasks onto an already-failed or saturated shared MCP blocker.
                existing_blocker = ""
                if existing_deps:
                    blocker_counts: dict[str, int] = {}
                    for dep in existing_deps:
                        bk = str(dep.get("blocker_key") or "").strip()
                        if bk:
                            blocker_counts[bk] = blocker_counts.get(bk, 0) + 1
                    latest_by_task: dict[str, str] = {}
                    for r in self.store.list_runs(project_id=pid, limit=100):
                        tk_r = str(r.get("task_key") or "")
                        if tk_r and tk_r not in latest_by_task:
                            latest_by_task[tk_r] = str(r.get("status") or "")
                    for cand_bk, cnt in blocker_counts.items():
                        st_bk = latest_by_task.get(cand_bk, "")
                        if st_bk not in ("failed", "budget_exhausted", "rejected", "needs_info") and cnt < 2:
                            existing_blocker = cand_bk
                            break
                parent_keys: list[str] = []
                caps: list[str] = []
                for ap in approvals:
                    payload = ap.get("payload") or {}
                    tk = str(payload.get("task_key") or "").strip()
                    if tk and tk not in parent_keys:
                        parent_keys.append(tk)
                    for cap in payload.get("missing_mcp_capabilities") or []:
                        c_str = redact_text(str(cap).strip())
                        if c_str and c_str not in caps:
                            caps.append(c_str)
                if not caps:
                    continue

                entry: dict[str, Any] = {
                    "project_id": pid,
                    "approval_ids": [a["approval_id"] for a in approvals],
                    "parent_keys": parent_keys,
                    "capabilities_count": len(caps),
                    "reused_blocker": existing_blocker,
                }
                if apply:
                    try:
                        blocker_key = existing_blocker
                        if not blocker_key:
                            parents_str = ", ".join(parent_keys) if parent_keys else pid
                            lines = [
                                f"Extend read-only MCP capabilities required by {parents_str}.",
                                "",
                                "Missing read-only MCP capabilities:",
                                *(f"- {c}" for c in caps[:15]),
                                "",
                                "Security constraint: read-only diagnostic metadata only, restricted to authorized support/developer roles; never expose raw client data or write methods.",
                            ]
                            idem_hash = hashlib.sha256(f"{pid}:{','.join(sorted(a['approval_id'] for a in approvals))}".encode()).hexdigest()[:16]
                            created = self._invoke_intake(
                                project_id=pid,
                                text="\n".join(lines),
                                task_type="Task",
                                idempotency_key=f"supervisor-mcp-{idem_hash}",
                            )
                            blocker_key = str(created.get("ticket_key") or "")
                            entry["ticket_key"] = blocker_key
                        else:
                            entry["ticket_key"] = blocker_key
                            tracker = self.trackers_by_board.get(prof.tracker.board_id)
                            if tracker is not None:
                                extra_body = (
                                    f"Additional read-only MCP capabilities requested by {', '.join(parent_keys) or pid}:\n"
                                    + "\n".join(f"- {c}" for c in caps[:10])
                                )
                                tracker.post_comment(
                                    blocker_key,
                                    redact_text(extra_body),
                                    idempotency_key=f"supervisor-mcp-append-{approvals[-1]['approval_id']}",
                                )

                        if blocker_key:
                            for ap in approvals:
                                self.store.decide_approval(ap["approval_id"], "approved", "supervisor:auto_mcp_readonly")
                                ap_run = self.store.get_run(ap["run_id"])
                                if ap_run is not None:
                                    self.store.upsert_run(
                                        run_id=ap_run["run_id"],
                                        project_id=ap_run["project_id"],
                                        board_id=ap_run["board_id"],
                                        task_key=ap_run["task_key"],
                                        task_version=ap_run["task_version"],
                                        work_type=ap_run["work_type"],
                                        complexity=ap_run["complexity"],
                                        status="approved",
                                        summary=f"Auto-routed MCP gap to {blocker_key} by supervisor",
                                        tokens_used=int(ap_run.get("tokens_used", 0)),
                                        cost_usd=float(ap_run.get("cost_usd", 0.0)),
                                        is_backlog=bool(ap_run.get("is_backlog", False)),
                                    )
                            for tk in parent_keys:
                                self.store.add_dependency(
                                    project_id=pid,
                                    board_id=prof.tracker.board_id,
                                    blocked_key=tk,
                                    blocker_key=blocker_key,
                                    reason="mcp_capability_needed",
                                )
                            self.journal.emit(
                                str(uuid4()),
                                "supervisor_mcp",
                                "confirmed",
                                entry,
                                project_id=pid,
                                task_key=blocker_key,
                            )
                    except Exception as exc:
                        report["errors"].append(f"mcp_followup:{pid}: {redact_text(str(exc))}")
                report["mcp_followups"].append(entry)

        # 2b. Post-PR merge & conflict watchdog (strictly latest run per task).
        seen_tasks: set[tuple[str, str]] = set()
        merged_task_keys: set[tuple[str, str]] = set()
        sr_deploy_results: dict[tuple[str, str], dict[str, Any]] = {}

        def _ensure_sr_runtime_deployed(sr_pid: str, sr_key: str) -> dict[str, Any]:
            pair = (sr_pid, sr_key)
            if pair in sr_deploy_results:
                return sr_deploy_results[pair]
            if auto_sync_result is not None and auto_sync_result.get("ok") and auto_sync_result.get("status") in (
                "deployed",
                "up_to_date",
                "scheduled_restart",
            ):
                sr_deploy_results[pair] = auto_sync_result
                return auto_sync_result
            if self.runtime_deploy_hook is None:
                res = {"ok": True, "status": "disabled"}
                sr_deploy_results[pair] = res
                return res
            try:
                raw_res = self.runtime_deploy_hook(sr_pid, sr_key)
                res = dict(raw_res) if isinstance(raw_res, dict) else {"ok": bool(raw_res)}
            except Exception as exc:
                res = {"ok": False, "status": "failed", "error": redact_text(str(exc))[:300]}
            sr_deploy_results[pair] = res
            report["runtime_deploy"].append({"project_id": sr_pid, "task_key": sr_key, **res})
            if not res.get("ok"):
                err_txt = str(res.get("error") or res.get("status") or "runtime deploy failed")
                report["errors"].append(f"runtime_deploy:{sr_pid}/{sr_key}: {redact_text(err_txt)[:240]}")
                alert_msg = (
                    f"[Autofixer] Самопочинка {sr_key} смерджена, но обновление runtime не удалось "
                    f"(status={res.get('status') or 'failed'}): {redact_text(err_txt)[:220]}. "
                    "Зависимые задачи остаются заблокированы до успешной выкладки."
                )
                if self._notify_once(f"supervisor:runtime_deploy_failed:{sr_pid}:{sr_key}", alert_msg, apply=apply):
                    report["notifications"].append(alert_msg)
            return res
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
                if run_status == "merged":
                    merged_task_keys.add(key_pair)
                # Reconcile board card to DONE once if still open, without rewriting run status or timestamps.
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
                merged_task_keys.add(key_pair)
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
                    if prof.mode == "self_repair" and self.runtime_deploy_hook is not None:
                        _ensure_sr_runtime_deployed(pid, tk)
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
            entry = {
                "run_id": run["run_id"],
                "project_id": pid,
                "task_key": tk,
                "branch": run["branch"],
                "conflicts": conflict_map,
            }
            report["pr_conflicts"].append(entry)
            if apply:
                tracker = self.trackers_by_board.get(prof.tracker.board_id)
                moved_back = False
                if tracker is not None:
                    comment = (
                        f"Обнаружен конфликт ветки {run['branch']} со свежей целевой веткой:\n"
                        + "\n".join(conflict_lines)
                        + f"\nВозвращаю задачу в «{prof.tracker.todo}» для автоматической пересборки."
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
                    # Push conflicted PR to the front of the queue unless the operator explicitly held it.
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
                    summary=redact_text(
                        f"Конфликт ветки {run['branch']} со свежей целевой веткой:\n" + "\n".join(conflict_lines)
                    ),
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
                msg = (
                    f"[Autofixer · Конфликт PR] {pid} · {tk}\n"
                    f"Что случилось: целевая ветка ушла вперёд, ветка {run['branch']} конфликтует:\n"
                    + "\n".join(conflict_lines)
                    + "\n"
                    f"Что сделано: {'вернул задачу в ' + prof.tracker.todo + ' и оставил комментарий со списком файлов' if moved_back else 'зафиксировал конфликт (не удалось перевести карточку)'}.\n"
                    "Что будет дальше: воркер автоматически пересоберёт задачу от свежей целевой ветки и откроет обновлённый PR.\n"
                    "Что делать тебе: ничего срочного — при желании закрой устаревший PR после появления нового."
                )
                self._notify_once(flag, msg, apply=True)

        # 3. Unblock waiting tasks once their blocker ticket/PR resolves.
        merged_prs_by_task: dict[tuple[str, str], dict[str, str]] = {}
        for run in self.store.list_runs(limit=100):
            if run.get("status") == "merged" and run.get("project_id") and run.get("task_key"):
                pair = (str(run["project_id"]), str(run["task_key"]))
                if pair not in merged_prs_by_task and isinstance(run.get("pr_urls"), dict):
                    merged_prs_by_task[pair] = dict(run["pr_urls"])

        for dep in self.store.list_dependencies(status="waiting"):
            pid = str(dep["project_id"])
            prof = self.profiles.get(pid)
            tracker = self.trackers_by_board.get(str(dep["board_id"]))
            if prof is None or tracker is None:
                continue
            reason = str(dep.get("reason") or "")
            blocker_raw = str(dep.get("blocker_key") or "")

            # 3a. External open PR dependency: poll PR status via hosting_factory.
            if reason == "covered_by_open_pr" and blocker_raw.startswith("pr:"):
                if self.hosting_factory is None:
                    continue
                spec_part, _, pr_url = blocker_raw.partition("|")
                parts = spec_part.split(":")
                repo_alias = parts[1] if len(parts) >= 3 else ""
                repo_cfg = prof.repos.get(repo_alias)
                if repo_cfg is None or not repo_cfg.delivery.provider or not pr_url:
                    continue
                try:
                    provider = self.hosting_factory(repo_cfg.delivery.provider)
                    pr_st = provider.get_pr_status(repo_cfg=repo_cfg, pr_url=pr_url)
                except Exception as exc:
                    report["errors"].append(f"ext_pr_check:{blocker_raw}: {redact_text(str(exc))[:180]}")
                    continue
                pr_state = (pr_st.state or "").strip().lower()
                non_competing = (
                    not pr_st.merged
                    and pr_state not in ("closed", "declined", "superseded")
                    and not is_competing_pr_branches(pr_st.source_branch, pr_st.target_branch, repo_cfg)
                )
                if not pr_st.merged and pr_state not in ("closed", "declined", "superseded") and not non_competing:
                    continue
                target_col = prof.tracker.review if pr_st.merged else prof.tracker.todo
                if pr_st.merged:
                    comment_txt = f"Внешний PR {repo_alias} #{pr_st.number} смерджен ({pr_url}); перевожу {dep['blocked_key']} в «{target_col}» для проверки."
                    blocker_status = "merged"
                elif non_competing:
                    comment_txt = (
                        f"PR {repo_alias} #{pr_st.number} ({pr_st.source_branch} -> {pr_st.target_branch}) "
                        f"не конкурирует с целевой веткой ({pr_url}); снимаю блокировку и возвращаю {dep['blocked_key']} в «{target_col}»."
                    )
                    blocker_status = "non_competing"
                else:
                    comment_txt = f"Внешний PR {repo_alias} #{pr_st.number} закрыт без мерджа ({pr_url}, статус: {pr_state}); возвращаю {dep['blocked_key']} в «{target_col}»."
                    blocker_status = pr_state
                entry = {
                    "dep_id": dep["dep_id"],
                    "project_id": pid,
                    "blocked_key": dep["blocked_key"],
                    "blocker_key": blocker_raw,
                    "blocker_status": blocker_status,
                    "moved_to": target_col,
                }
                if apply:
                    blocked_key = str(dep["blocked_key"])
                    safe_post_comment(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task_key=blocked_key,
                        body=comment_txt,
                        idempotency_key=f"supervisor-extpr-comment-{dep['dep_id']}-{entry['blocker_status']}",
                    )
                    safe_transition(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task=None,
                        task_key=blocked_key,
                        target_column=target_col,
                        idempotency_key=f"supervisor-extpr-move-{dep['dep_id']}-{entry['blocker_status']}",
                    )
                    self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                    if hasattr(self.store, "sync_task_board_state"):
                        self.store.sync_task_board_state(pid, blocked_key, board_status=target_col)
                    # Auto-close stale pending approvals created for this external PR blocker and update run status.
                    closed_approvals: list[str] = []
                    for ap in self.store.list_approvals(status="pending"):
                        if str(ap.get("project_id") or "") != pid:
                            continue
                        if str(ap.get("kind") or "") not in ("covered_by_open_pr", "open_pr_overlap"):
                            continue
                        ap_payload = ap.get("payload") if isinstance(ap.get("payload"), dict) else {}
                        if str(ap_payload.get("task_key") or "").strip() != blocked_key:
                            continue
                        ap_id = str(ap["approval_id"])
                        self.store.decide_approval(ap_id, "approved" if non_competing else "rejected", "supervisor")
                        closed_approvals.append(ap_id)
                        ap_run = self.store.get_run(str(ap.get("run_id") or ""))
                        if ap_run is not None and ap_run.get("status") == "awaiting_approval":
                            new_status = "already_done" if pr_st.merged else ("approved" if non_competing else "rejected")
                            self.store.upsert_run(
                                run_id=str(ap_run["run_id"]),
                                project_id=str(ap_run["project_id"]),
                                board_id=str(ap_run["board_id"]),
                                task_key=str(ap_run["task_key"]),
                                task_version=int(ap_run.get("task_version") or 1),
                                work_type=str(ap_run.get("work_type") or "bug"),
                                complexity=str(ap_run.get("complexity") or "low"),
                                status=new_status,
                                branch=str(ap_run.get("branch") or ""),
                                repos=ap_run.get("repos") or {},
                                pr_urls=ap_run.get("pr_urls") or {},
                                diff_text=str(ap_run.get("diff_text") or ""),
                                summary=comment_txt,
                                tokens_used=int(ap_run.get("tokens_used") or 0),
                                cost_usd=float(ap_run.get("cost_usd") or 0.0),
                                is_backlog=bool(ap_run.get("is_backlog")),
                            )
                    if closed_approvals:
                        entry["closed_approvals"] = closed_approvals
                    self.journal.emit(
                        str(uuid4()),
                        "supervisor_unblock",
                        "confirmed",
                        entry,
                        project_id=pid,
                        task_key=blocked_key,
                    )
                report["unblocked_tasks"].append(entry)
                continue

            # 3a-sr. Cross-project/cross-board self-repair blocker: unblock affected tasks once self-repair reaches DONE/merged.
            if reason == "self_repair_needed" and blocker_raw.startswith("self_repair:"):
                parts = blocker_raw.split(":", 2)
                sr_pid = parts[1] if len(parts) == 3 else ""
                sr_key = parts[2] if len(parts) == 3 else ""
                sr_prof = self.profiles.get(sr_pid)
                sr_tracker = self.trackers_by_board.get(sr_prof.tracker.board_id) if sr_prof is not None else None
                sr_merged = (sr_pid, sr_key) in merged_task_keys
                sr_status = "merged" if sr_merged else ""
                if not sr_merged:
                    if sr_tracker is None or not sr_key:
                        continue
                    try:
                        sr_task = sr_tracker.get_task(sr_key)
                        sr_status = sr_task.status
                    except Exception as exc:
                        report["errors"].append(f"sr_dep_check:{sr_key}: {redact_text(str(exc))}")
                        continue
                    sr_done_col = sr_prof.tracker.done.strip().lower() if (sr_prof and sr_prof.tracker.done) else ""
                    sr_st_norm = sr_status.strip().lower()
                    if sr_st_norm not in DONE_STATUSES and (not sr_done_col or sr_st_norm != sr_done_col):
                        continue
                if apply and self.runtime_deploy_hook is not None:
                    dep_deploy = _ensure_sr_runtime_deployed(sr_pid, sr_key)
                    if not dep_deploy.get("ok"):
                        continue
                target_col = prof.tracker.todo
                comment_txt = (
                    f"Задача самопочинки {sr_key} завершена ({sr_status}); "
                    f"возвращаю {dep['blocked_key']} в «{target_col}» для повторного запуска."
                )
                entry = {
                    "dep_id": dep["dep_id"],
                    "project_id": pid,
                    "blocked_key": dep["blocked_key"],
                    "blocker_key": blocker_raw,
                    "blocker_status": sr_status,
                    "moved_to": target_col,
                }
                if apply:
                    blocked_key = str(dep["blocked_key"])
                    safe_post_comment(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task_key=blocked_key,
                        body=comment_txt,
                        idempotency_key=f"supervisor-sr-unblock-comment-{dep['dep_id']}",
                    )
                    moved_todo = safe_transition(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task=None,
                        task_key=blocked_key,
                        target_column=target_col,
                        idempotency_key=f"supervisor-sr-unblock-move-{dep['dep_id']}",
                    )
                    if moved_todo and hasattr(self.store, "sync_task_board_state"):
                        self.store.sync_task_board_state(pid, blocked_key, board_status=target_col)
                    self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                    self.journal.emit(
                        str(uuid4()),
                        "supervisor_unblock",
                        "confirmed",
                        entry,
                        project_id=pid,
                        task_key=blocked_key,
                    )
                report["unblocked_tasks"].append(entry)
                continue

            # 3b. Internal blocker ticket (mcp_capability_needed -> todo; duplicate_of -> review).
            try:
                blocker = tracker.get_task(blocker_raw)
            except Exception as exc:
                report["errors"].append(f"dep_check:{blocker_raw}: {redact_text(str(exc))}")
                continue
            blocker_merged = (pid, blocker_raw) in merged_task_keys
            blocker_runs = [r for r in self.store.list_runs(project_id=pid, limit=100) if str(r.get("task_key")) == blocker_raw]
            blocker_latest_status = str(blocker_runs[0].get("status") or "").lower() if blocker_runs else ""
            dep_created = _parse_iso(str(dep.get("created_at") or ""))
            dep_age_hours = ((now - dep_created).total_seconds() / 3600.0) if dep_created is not None else 0.0
            revive_key = f"auto_revive:{pid}:{blocker_raw}"
            revive_count = int(self.store.get_flag(revive_key) or "0")

            # Auto-revive a failed blocker once/twice so dependent tasks don't freeze indefinitely.
            if (
                reason == "mcp_capability_needed"
                and not blocker_merged
                and blocker.status.strip().lower() not in DONE_STATUSES
                and blocker_latest_status in ("failed", "budget_exhausted")
                and blocker.status.strip().lower() not in {prof.tracker.todo.lower(), prof.tracker.progress.lower()}
                and revive_count < 2
                and not self.budgets.is_paused(pid)
            ):
                if apply:
                    moved_rev = safe_transition(
                        self.store,
                        tracker,
                        project_id=pid,
                        board_id=prof.tracker.board_id,
                        task=blocker,
                        task_key=blocker_raw,
                        target_column=prof.tracker.todo,
                        idempotency_key=f"supervisor-revive-{pid}-{blocker_raw}-{revive_count + 1}",
                    )
                    if moved_rev:
                        self.store.set_flag(revive_key, str(revive_count + 1))
                        if hasattr(self.store, "sync_task_board_state"):
                            self.store.sync_task_board_state(pid, blocker_raw, board_status=prof.tracker.todo)
                        self.journal.emit(
                            str(uuid4()),
                            "supervisor_revive",
                            "confirmed",
                            {"project_id": pid, "task_key": blocker_raw, "attempt": revive_count + 1, "moved_to": prof.tracker.todo},
                            project_id=pid,
                            task_key=blocker_raw,
                        )
                        report["unblocked_tasks"].append(
                            {"project_id": pid, "task_key": blocker_raw, "action": "auto_revive_blocker", "moved_to": prof.tracker.todo}
                        )
                continue

            # Release blocked tasks if blocker was rejected/obsolete or exceeded 48h TTL after exhausting retries.
            blocker_abandoned = (
                reason == "mcp_capability_needed"
                and not blocker_merged
                and (
                    blocker_latest_status in ("rejected", "obsolete", "needs_info")
                    or (dep_age_hours >= 48.0 and revive_count >= 2 and blocker_latest_status in ("failed", "budget_exhausted"))
                )
            )
            if blocker.status.strip().lower() not in DONE_STATUSES and not blocker_merged and not blocker_abandoned:
                continue
            is_dup = reason == "duplicate_of"
            target_col = prof.tracker.review if is_dup else prof.tracker.todo
            pr_map = merged_prs_by_task.get((pid, blocker_raw), {})
            pr_suffix = (
                "\n" + "\n".join(f"- {a}: {u}" for a, u in sorted(pr_map.items()))
                if pr_map
                else ""
            )
            if blocker_abandoned:
                comment_txt = (
                    f"Блокер {blocker.key} завершён без исправления ({blocker_latest_status}); "
                    f"снимаю блокировку и возвращаю {dep['blocked_key']} в «{target_col}»."
                )
            elif is_dup:
                comment_txt = f"Общее исправление по связанной задаче {blocker.key} смерджено{pr_suffix}\nПеревожу {dep['blocked_key']} в «{target_col}» для проверки."
            else:
                comment_txt = f"Blocker {blocker.key} is now {blocker.status}; returning {dep['blocked_key']} to {target_col} for retry."
            entry = {
                "dep_id": dep["dep_id"],
                "project_id": pid,
                "blocked_key": dep["blocked_key"],
                "blocker_key": blocker_raw,
                "blocker_status": "abandoned" if blocker_abandoned else ("merged" if blocker_merged else blocker.status),
                "moved_to": target_col,
            }
            if apply:
                blocked_key = str(dep["blocked_key"])
                safe_post_comment(
                    self.store,
                    tracker,
                    project_id=pid,
                    board_id=prof.tracker.board_id,
                    task_key=blocked_key,
                    body=comment_txt,
                    idempotency_key=f"supervisor-unblock-comment-{dep['dep_id']}",
                )
                safe_transition(
                    self.store,
                    tracker,
                    project_id=pid,
                    board_id=prof.tracker.board_id,
                    task=None,
                    task_key=blocked_key,
                    target_column=target_col,
                    idempotency_key=f"supervisor-unblock-move-{dep['dep_id']}",
                )
                self.store.mark_dependency_unblocked(str(dep["dep_id"]))
                self.journal.emit(
                    str(uuid4()),
                    "supervisor_unblock",
                    "confirmed",
                    entry,
                    project_id=pid,
                    task_key=blocked_key,
                )
            report["unblocked_tasks"].append(entry)

        # 4. Self-repair intake & out-of-band incident diagnostics for recurring engine failures and stale runs.
        self_prof = next((p for p in self.profiles.values() if p.mode == "self_repair"), None)
        if self_prof is not None and not self.budgets.is_paused(None) and not self.budgets.is_paused(self_prof.id):
            since_iso = (now - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            recent_events = self.store.list_events_since(since_iso, limit=500)
            grouped: dict[str, list[dict[str, Any]]] = {}
            for ev in recent_events:
                if ev.get("state") != "rejected" or ev.get("stage") not in ("edit", "plan", "audit", "review"):
                    continue
                if ev.get("project_id") == self_prof.id:
                    continue  # Avoid self-repair feedback loops
                details = ev.get("details") or {}
                err = str(details.get("error") or "").strip()
                if not err:
                    continue
                sig = normalize_failure_signature(str(ev["stage"]), err)
                grouped.setdefault(sig, []).append(ev)

            recent_sr_count = self.store.count_recent_fingerprints(
                self_prof.id, since_iso, status="ticketed", exclude_closed=True
            )
            report["diagnoses"] = []

            def _diagnose_incident(
                kind: str,
                sig_text: str,
                evs: list[dict[str, Any]],
                stale_list: list[dict[str, Any]] | None = None,
                already_taken: list[str] | None = None,
            ) -> IncidentDiagnosis | None:
                if self.investigator is None:
                    return None
                try:
                    return self.investigator.diagnose(
                        project_id=self_prof.id,
                        budget_policy=self_prof.budgets,
                        incident_kind=kind,
                        signature=sig_text,
                        events=evs,
                        stale_runs=stale_list,
                        already_taken_actions=already_taken,
                        report_language=self_prof.autonomy.report_language or "ru",
                    )
                except Exception as exc:
                    report["errors"].append(f"investigator:{kind}: {redact_text(str(exc))}")
                    return None

            for sig, evs in sorted(grouped.items(), key=lambda kv: -len(kv[1])):
                if len(evs) < failure_threshold:
                    continue
                fp = "supervisor:sr:" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:16]
                existing_fp = self.store.get_fingerprint(fp)
                if existing_fp is not None and float(existing_fp.get("cooldown_until", 0.0)) > time.time():
                    continue
                if max_self_repair_per_day is not None and max_self_repair_per_day > 0 and recent_sr_count >= max_self_repair_per_day:
                    break
                sr_entry: dict[str, Any] = {
                    "signature": sig,
                    "occurrences": len(evs),
                    "fingerprint": fp,
                }
                if apply:
                    diag = _diagnose_incident("recurring_failure", sig, evs)
                    if diag is not None:
                        sr_entry["diagnosis"] = {
                            "summary": diag.summary,
                            "root_cause": diag.root_cause,
                            "suspected_file": diag.suspected_file,
                            "recommended_action": diag.recommended_action,
                            "is_engine_bug": diag.is_engine_bug,
                            "model": diag.model,
                        }
                        report["diagnoses"].append(sr_entry["diagnosis"])
                        if not diag.is_engine_bug:
                            self.store.upsert_fingerprint(
                                fingerprint=fp,
                                project_id=self_prof.id,
                                monitor_name="supervisor",
                                count_delta=len(evs),
                                cooldown_until=time.time() + 24 * 3600,
                                status="alerted",
                                ticket_key="",
                            )
                            alert_msg = (
                                f"[Autofixer · Сбой внешней среды/конфига]\n"
                                f"Что случилось: {diag.format_for_operator()}\n"
                                f"Что сделано: тикет на правку кода не создавался (проблема не в коде движка); повторные алерты по этой ошибке приглушены на 24ч.\n"
                                f"Что будет дальше: автоматика сама эту проблему не исправит, задачи могут снова упираться в неё.\n"
                                f"Что делать тебе: {diag.recommended_action or 'проверить квоты, доступы или настройки профиля.'}"
                            )
                            if self._notify_once(f"supervisor:notified:diag:{fp}", alert_msg, apply=True):
                                report["notifications"].append({"type": "diagnosis", "fingerprint": fp})
                            continue
                    if self.intake_handler is not None:
                        try:
                            if diag is not None:
                                text = (
                                    f"Recurring autofixer engine failure ({len(evs)} occurrences in {lookback_hours}h): {sig}\n\n"
                                    f"{diag.format_for_operator()}\n\n"
                                    "Fix the root cause in autofixer with a regression unit test and verify with Docker checks."
                                )
                            else:
                                text = (
                                    f"Recurring autofixer engine failure ({len(evs)} occurrences in {lookback_hours}h): {sig}\n\n"
                                    "Fix the root cause in autofixer with a regression unit test and verify with Docker checks."
                                )
                            created = self._invoke_intake(
                                project_id=self_prof.id,
                                text=text,
                                task_type="Bug",
                                idempotency_key=f"supervisor-sr-{fp}",
                            )
                            ticket_key = str(created.get("ticket_key") or "")
                            sr_entry["ticket_key"] = ticket_key
                            self.store.upsert_fingerprint(
                                fingerprint=fp,
                                project_id=self_prof.id,
                                monitor_name="supervisor",
                                count_delta=len(evs),
                                cooldown_until=time.time() + 24 * 3600,
                                status="ticketed",
                                ticket_key=ticket_key,
                            )
                            recent_sr_count += 1
                            if ticket_key:
                                for ev_item in evs:
                                    ev_pid = str(ev_item.get("project_id") or "")
                                    ev_tk = str(ev_item.get("task_key") or "")
                                    ev_prof = self.profiles.get(ev_pid)
                                    if ev_prof is not None and ev_tk and ev_pid != self_prof.id:
                                        self.store.add_dependency(
                                            project_id=ev_pid,
                                            board_id=ev_prof.tracker.board_id,
                                            blocked_key=ev_tk,
                                            blocker_key=f"self_repair:{self_prof.id}:{ticket_key}",
                                            reason="self_repair_needed",
                                        )
                            self.journal.emit(
                                str(uuid4()),
                                "supervisor_self_repair",
                                "confirmed",
                                sr_entry,
                                project_id=self_prof.id,
                                task_key=ticket_key,
                            )
                            if diag is not None:
                                ticket_label = ticket_key or self_prof.id
                                alert_msg = (
                                    f"[Autofixer · Сбой движка · создан тикет {ticket_label}]\n"
                                    f"Что случилось: {diag.format_for_operator()}\n"
                                    f"Что сделано: супервизор создал задачу {ticket_label} в {self_prof.id} с диагнозом.\n"
                                    f"Что будет дальше: воркер сам возьмёт {ticket_label} в работу, соберёт правку на изолированной копии и пришлёт ветку на ревью.\n"
                                    f"Что делать тебе: сейчас ничего не нужно — просто для сведения."
                                )
                                if self._notify_once(f"supervisor:notified:diag:{fp}", alert_msg, apply=True):
                                    report["notifications"].append({"type": "diagnosis", "fingerprint": fp, "ticket_key": ticket_key})
                        except Exception as exc:
                            report["errors"].append(f"self_repair:{fp}: {redact_text(str(exc))}")
                report["self_repair_tickets"].append(sr_entry)

            # Also diagnose newly recovered stale runs (e.g., uncaught worker crashes) out-of-band.
            if apply and report["stale_runs"] and self.investigator is not None:
                stale_sig = "stale_worker_runs:" + ",".join(sorted({str(r["project_id"]) for r in report["stale_runs"]}))
                stale_fp = "supervisor:stale:" + hashlib.sha256(stale_sig.encode("utf-8")).hexdigest()[:16]
                existing_stale_fp = self.store.get_fingerprint(stale_fp)
                if existing_stale_fp is None or float(existing_stale_fp.get("cooldown_until", 0.0)) <= time.time():
                    stale_tasks = ", ".join(f"{r['project_id']}/{r['task_key']}" for r in report["stale_runs"][:4])
                    diag = _diagnose_incident(
                        "stale_worker_run",
                        stale_sig,
                        recent_events[:12],
                        stale_list=report["stale_runs"],
                        already_taken=[f"Supervisor already marked stale running run(s) as failed in state.db: {stale_tasks}"],
                    )
                    if diag is not None:
                        report["diagnoses"].append({
                            "summary": diag.summary,
                            "root_cause": diag.root_cause,
                            "suspected_file": diag.suspected_file,
                            "recommended_action": diag.recommended_action,
                            "is_engine_bug": diag.is_engine_bug,
                            "model": diag.model,
                        })
                        ticket_key = ""
                        status_val = "alerted"
                        quota_hit = False
                        if diag.is_engine_bug and self.intake_handler is not None:
                            quota_ok = (
                                max_self_repair_per_day is None
                                or max_self_repair_per_day <= 0
                                or recent_sr_count < max_self_repair_per_day
                            )
                            if quota_ok:
                                try:
                                    created = self._invoke_intake(
                                        project_id=self_prof.id,
                                        text=(
                                            f"Worker stale/crashed runs recovered by supervisor ({len(report['stale_runs'])} run(s))\n\n"
                                            f"{diag.format_for_operator()}\n\n"
                                            "Fix the root cause in autofixer with a regression unit test and verify with Docker checks."
                                        ),
                                        task_type="Bug",
                                        idempotency_key=f"supervisor-sr-{stale_fp}",
                                    )
                                    ticket_key = str(created.get("ticket_key") or "")
                                    status_val = "ticketed"
                                    recent_sr_count += 1
                                    if ticket_key:
                                        for sr_item in report["stale_runs"]:
                                            st_pid = str(sr_item.get("project_id") or "")
                                            st_tk = str(sr_item.get("task_key") or "")
                                            st_prof = self.profiles.get(st_pid)
                                            if st_prof is not None and st_tk and st_pid != self_prof.id:
                                                self.store.add_dependency(
                                                    project_id=st_pid,
                                                    board_id=st_prof.tracker.board_id,
                                                    blocked_key=st_tk,
                                                    blocker_key=f"self_repair:{self_prof.id}:{ticket_key}",
                                                    reason="self_repair_needed",
                                                )
                                    report["self_repair_tickets"].append({
                                        "signature": stale_sig,
                                        "occurrences": len(report["stale_runs"]),
                                        "fingerprint": stale_fp,
                                        "ticket_key": ticket_key,
                                    })
                                except Exception as exc:
                                    report["errors"].append(f"self_repair:{stale_fp}: {redact_text(str(exc))}")
                            else:
                                quota_hit = True
                        cooldown_secs = 300 if quota_hit else 24 * 3600
                        self.store.upsert_fingerprint(
                            fingerprint=stale_fp,
                            project_id=self_prof.id,
                            monitor_name="supervisor",
                            count_delta=len(report["stale_runs"]),
                            cooldown_until=time.time() + cooldown_secs,
                            status=status_val,
                            ticket_key=ticket_key,
                        )
                        if ticket_key:
                            done_line = f"сбросил зависший прогон ({stale_tasks}) в failed и создал тикет самопочинки {ticket_key} в {self_prof.id}."
                            next_line = f"воркер сам возьмёт {ticket_key} в работу и соберёт ветку с фиксом."
                            you_line = "сейчас ничего не нужно — просто для сведения."
                            hdr = f"[Autofixer · Завис прогон ({stale_tasks}) · создан тикет {ticket_key}]"
                        elif quota_hit:
                            done_line = f"сбросил зависший прогон ({stale_tasks}) в failed; новый тикет в {self_prof.id} не создан (достигнут суточный лимит {recent_sr_count}/{max_self_repair_per_day})."
                            next_line = "задача освобождена от зависшей блокировки; если ошибка повторится после сброса лимита, супервизор заведёт тикет сам."
                            you_line = "ничего срочного не требуется (если хочешь починить раньше — посмотри задачу/ветку вручную)."
                            hdr = f"[Autofixer · Завис прогон ({stale_tasks}) · сброшен]"
                        else:
                            done_line = f"сбросил зависший прогон ({stale_tasks}) в failed; тикет на код не создавался (похоже на внешний/конфиг сбой)."
                            next_line = "воркер попробует продолжить очередь по расписанию, но внешний сбой может повториться."
                            you_line = diag.recommended_action or "проверить внешние лимиты или настройки профиля."
                            hdr = f"[Autofixer · Завис прогон ({stale_tasks}) · сброшен]"
                        msg = (
                            f"{hdr}\n"
                            f"Что случилось: {diag.format_for_operator()}\n"
                            f"Что сделано: {done_line}\n"
                            f"Что будет дальше: {next_line}\n"
                            f"Что делать тебе: {you_line}"
                        )
                        if self._notify_once(f"supervisor:notified:diag:{stale_fp}", msg, apply=True):
                            report["notifications"].append({"type": "diagnosis", "fingerprint": stale_fp, "ticket_key": ticket_key})

        # 5. Deduplicated Level-2 escalations & ready-branch alerts (never spam).
        for ap in self.store.list_approvals(status="pending"):
            ap_id = str(ap["approval_id"])
            flag = f"supervisor:notified:approval:{ap_id}"
            payload = ap.get("payload") or {}
            tk = str(payload.get("task_key") or ap.get("run_id", "")[:8])
            human = format_approval_summary(ap)
            msg = (
                f"[Autofixer · Нужно твоё решение] {ap['project_id']} · {tk}\n"
                f"{human}\n"
                f"Что сделано: задача поставлена на паузу до подтверждения.\n"
                f"Что будет дальше: после «Одобрить» задача автоматически вернётся в работу; после «Отклонить» останется остановленной.\n"
                f"Что делать тебе: нажми кнопку ниже (или /approve {ap_id} / /reject {ap_id})."
            )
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
            if pr_map:
                pr_lines = "\n".join(f"- {alias}: {url}" for alias, url in sorted(pr_map.items()))
                pr_block = f"\nPR по задаче:\n{pr_lines}" if "PR:" not in human else ""
                done_line = f"открыты PR ({len(pr_map)} репо) из ветки {run['branch']}, офлайн-тесты и ревью пройдены (в прод ничего не выкатывалось)."
                you_line = "перейди по ссылкам PR выше, проверь изменения и смержи вручную."
                hdr = f"[Autofixer · Готовы PR] {run['project_id']} · {run['task_key']}"
            else:
                pr_block = ""
                done_line = f"правка собрана в локальной ветке {run['branch']}, офлайн-тесты и ревью пройдены (в прод ничего не выкатывалось)."
                you_line = f"проверь ветку {run['branch']} и при необходимости смержи вручную."
                hdr = f"[Autofixer · Готова ветка] {run['project_id']} · {run['task_key']}"
            msg = (
                f"{hdr}\n"
                f"{human}{pr_block}\n"
                f"Что сделано: {done_line}\n"
                f"Что будет дальше: изменения ждут ручного ревью и мержа.\n"
                f"Что делать тебе: {you_line}"
            )
            if self._notify_once(flag, msg, apply=apply, merge_run_id=(rid if pr_map else "")):
                report["notifications"].append({"type": "published", "run_id": rid, "project_id": run["project_id"], "task_key": run["task_key"], "branch": run["branch"], "pr_urls": pr_map})

        return report
