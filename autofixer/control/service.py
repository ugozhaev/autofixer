"""Unified Command/Query Service API backing CLI, HTTP/SSE, Web UI, Herdr mod, messengers, and MCP."""
from dataclasses import dataclass
import inspect
from typing import Any, Callable, Literal
from uuid import uuid4

from ..core.budgets import BudgetManager
from ..core.models import ProjectProfile
from ..core.receipts import ReceiptStore
from ..core.security import redact_text
from ..core.summary import format_approval_summary, format_run_summary
from ..observability.journal import EventJournal
from ..observability.store import StateStore

TokenScope = Literal["read", "intake", "control"]
SCOPE_ORDER = {"read": 1, "intake": 2, "control": 3}


class ForbiddenError(PermissionError):
    pass


class NotFoundError(KeyError):
    pass


@dataclass(frozen=True)
class AuthContext:
    actor: str
    scope: TokenScope


class ControlService:
    """Single source of truth for all control, query, approval, and intake operations."""

    def __init__(
        self,
        *,
        store: StateStore,
        journal: EventJournal,
        budgets: BudgetManager,
        profiles: list[ProjectProfile] | None = None,
        receipt_stores: dict[str, ReceiptStore] | None = None,
        intake_handler: Callable[..., dict[str, Any]] | None = None,
        poll_handler: Callable[[], dict[str, Any]] | None = None,
        sprint_handler: Callable[[str, str, bool], dict[str, Any]] | None = None,
        approval_resume_handler: Callable[[str, str, str], dict[str, Any]] | None = None,
    ):
        self.store = store
        self.journal = journal
        self.budgets = budgets
        self.profiles = {p.id: p for p in (profiles or [])}
        self.receipt_stores = dict(receipt_stores or {})
        self.intake_handler = intake_handler
        self.poll_handler = poll_handler
        self.sprint_handler = sprint_handler
        self.approval_resume_handler = approval_resume_handler

    @staticmethod
    def _require_scope(auth: AuthContext, required: TokenScope) -> None:
        if SCOPE_ORDER.get(auth.scope, 0) < SCOPE_ORDER[required]:
            raise ForbiddenError(f"scope {required!r} required; token has {auth.scope!r}")

    def _run_idempotent(
        self,
        command: str,
        idempotency_key: str | None,
        action: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        if idempotency_key:
            cached = self.store.get_idempotency(idempotency_key)
            if cached is not None:
                if cached["command"] != command:
                    raise ValueError("idempotency key reused for different command")
                return cached["response"]
        result = action()
        if idempotency_key:
            self.store.save_idempotency(idempotency_key, command, result)
        return result

    # -- Read operations (scope >= read) --

    def get_status(self, auth: AuthContext) -> dict[str, Any]:
        self._require_scope(auth, "read")
        runs = self.store.list_runs(limit=20)
        pending_approvals = self.store.list_approvals(status="pending")
        return {
            "ok": True,
            "budgets": self.budgets.snapshot(),
            "projects": [
                {
                    "id": p.id,
                    "mode": p.mode,
                    "board_id": p.tracker.board_id,
                    "tracker_type": p.tracker.type,
                    "repos": sorted(p.repos),
                    "paused": self.budgets.is_paused(p.id),
                }
                for p in self.profiles.values()
            ],
            "pending_approvals": len(pending_approvals),
            "recent_runs": len(runs),
        }

    def list_projects(self, auth: AuthContext) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return [
            {
                "id": p.id,
                "mode": p.mode,
                "paused": self.budgets.is_paused(p.id),
                "repos": {
                    alias: {"base": r.base, "delivery": r.delivery.mode}
                    for alias, r in p.repos.items()
                },
                "tracker": {"board_id": p.tracker.board_id, "type": p.tracker.type},
                "budgets": {
                    "max_tokens_per_task": p.budgets.max_tokens_per_task,
                    "daily_tokens": p.budgets.daily_tokens,
                    "daily_cost_usd": p.budgets.daily_cost_usd,
                },
            }
            for p in self.profiles.values()
        ]

    def list_runs(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        runs = self.store.list_runs(project_id=project_id, status=status, limit=min(max(1, limit), 200))
        for item in runs:
            item.pop("diff_text", None)
            item["human_summary"] = format_run_summary(item)
        return runs

    def get_run(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        run["events"] = self.store.list_events(run_id=run_id, limit=100)
        return run

    def get_run_diff(self, auth: AuthContext, run_id: str) -> dict[str, Any]:
        self._require_scope(auth, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise NotFoundError(f"run not found: {run_id}")
        return {"run_id": run_id, "branch": run["branch"], "repos": run["repos"], "diff": run.get("diff_text", "")}

    def list_approvals(self, auth: AuthContext, *, status: str | None = "pending") -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        items = self.store.list_approvals(status=status)
        for ap in items:
            raw_payload = ap.get("payload")
            payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
            ap["task_key"] = str(payload.get("task_key") or "")
            ap["task_title"] = redact_text(str(payload.get("task_title") or ""))
            ap["human_summary"] = format_approval_summary(ap)
        return items

    def list_ideas(self, auth: AuthContext, *, limit: int = 50) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_ideas(limit=min(max(1, limit), 200))

    def list_events(self, auth: AuthContext, *, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        self._require_scope(auth, "read")
        return self.store.list_events(project_id=project_id, limit=min(max(1, limit), 200))

    def trigger_poll(self, auth: AuthContext, *, idempotency_key: str | None = None) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            if self.poll_handler is None:
                return {"polled": False, "reason": "no poll handler configured"}
            return {"polled": True, "result": self.poll_handler()}

        return self._run_idempotent("poll", idempotency_key, _do)

    def get_sprint_status(self, auth: AuthContext, *, project_id: str = "") -> dict[str, Any]:
        self._require_scope(auth, "read")
        if self.sprint_handler is None:
            return {"ok": True, "items": []}
        return self.sprint_handler("status", project_id, True)

    def refill_sprint(
        self,
        auth: AuthContext,
        *,
        project_id: str = "",
        dry_run: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            if self.sprint_handler is None:
                return {"ok": False, "reason": "no sprint handler configured", "items": []}
            return self.sprint_handler("refill", project_id, dry_run)

        return self._run_idempotent("sprint_refill", idempotency_key, _do)

    # -- Intake operations (scope >= intake) --

    def submit_intake(
        self,
        auth: AuthContext,
        *,
        source: str,
        text: str,
        project_id: str = "",
        create_ticket: bool = False,
        labels: tuple[str, ...] = (),
        task_type: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "intake")
        clean_text = redact_text(text.strip())
        if not clean_text:
            raise ValueError("intake text cannot be empty")

        def _do() -> dict[str, Any]:
            ticket_key = ""
            extra: dict[str, Any] = {}
            if create_ticket and self.intake_handler is not None:
                sig = inspect.signature(self.intake_handler)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                kwargs: dict[str, Any] = {}
                if accepts_var_kw or "labels" in params:
                    kwargs["labels"] = labels
                if accepts_var_kw or "task_type" in params:
                    kwargs["task_type"] = task_type
                if accepts_var_kw or "idempotency_key" in params:
                    kwargs["idempotency_key"] = idempotency_key or ""
                extra = self.intake_handler(source, auth.actor, project_id, clean_text, **kwargs)
                ticket_key = str(extra.get("ticket_key", ""))
            idea = self.store.add_idea(
                str(uuid4()),
                source=source,
                sender=auth.actor,
                text=clean_text,
                project_id=project_id or str(extra.get("project_id", "")),
                ticket_key=ticket_key,
            )
            self.journal.emit(
                str(uuid4()),
                "intake_submit",
                "confirmed",
                {"idea_id": idea["idea_id"], "source": source, "ticket_key": ticket_key},
                project_id=idea["project_id"],
            )
            return {"idea": idea, **extra}

        return self._run_idempotent("submit_intake", idempotency_key, _do)

    # -- Control mutations (scope == control) --

    def pause(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            self.budgets.pause(project_id, reason=redact_text(reason))
            self.journal.emit(
                str(uuid4()),
                "control_pause",
                "paused",
                {"project_id": project_id or "global", "actor": auth.actor, "reason": redact_text(reason)},
                project_id=project_id or "",
            )
            return {"paused": True, "scope": project_id or "global"}

        return self._run_idempotent("pause", idempotency_key, _do)

    def resume(
        self,
        auth: AuthContext,
        *,
        project_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            self.budgets.resume(project_id)
            self.journal.emit(
                str(uuid4()),
                "control_resume",
                "confirmed",
                {"project_id": project_id or "global", "actor": auth.actor},
                project_id=project_id or "",
            )
            return {"paused": False, "scope": project_id or "global"}

        return self._run_idempotent("resume", idempotency_key, _do)

    def decide_approval(
        self,
        auth: AuthContext,
        approval_id: str,
        *,
        decision: Literal["approved", "rejected"],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            existing = self.store.get_approval(approval_id)
            if existing is None:
                raise NotFoundError(f"approval not found: {approval_id}")
            updated = self.store.decide_approval(approval_id, decision, auth.actor)
            assert updated is not None
            followup: dict[str, Any] = {}
            if (
                decision == "approved"
                and existing.get("kind") == "mcp_capability_needed"
                and self.intake_handler is not None
            ):
                payload = existing.get("payload") or {}
                caps = [str(c).strip() for c in payload.get("missing_mcp_capabilities", []) if str(c).strip()]
                parent_key = str(payload.get("task_key") or "")
                ctx_summary = redact_text(str(payload.get("summary") or ""))[:1500]
                lines = [
                    (
                        f"Extend read-only MCP capabilities required by {parent_key}."
                        if parent_key
                        else "Extend read-only MCP capabilities."
                    ),
                    "",
                    "Missing read-only MCP capabilities:",
                    *(f"- {cap}" for cap in caps),
                ]
                if ctx_summary:
                    lines.extend(["", "Context:", ctx_summary])
                sig = inspect.signature(self.intake_handler)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                kwargs: dict[str, Any] = {}
                if accepts_var_kw or "task_type" in params:
                    kwargs["task_type"] = "Task"
                if accepts_var_kw or "idempotency_key" in params:
                    kwargs["idempotency_key"] = f"mcp-followup-{approval_id}"
                followup = self.intake_handler(
                    "approval",
                    auth.actor,
                    updated["project_id"],
                    "\n".join(lines),
                    **kwargs,
                )

            resumed: dict[str, Any] = {}
            if (
                decision == "approved"
                and existing.get("kind") in ("feature_plan", "risk_path", "audit_confirm", "plan_review_rejected")
                and self.approval_resume_handler is not None
            ):
                payload = existing.get("payload") or {}
                tk = str(payload.get("task_key") or "").strip()
                if tk:
                    try:
                        resumed = self.approval_resume_handler(
                            str(updated["project_id"]),
                            tk,
                            str(existing.get("kind") or ""),
                        )
                    except Exception as exc:
                        resumed = {"error": redact_text(str(exc))}

            run = self.store.get_run(updated["run_id"])
            if run is not None:
                ticket_note = f" (follow-up {followup['ticket_key']})" if followup.get("ticket_key") else ""
                self.store.upsert_run(
                    run_id=run["run_id"],
                    project_id=run["project_id"],
                    board_id=run["board_id"],
                    task_key=run["task_key"],
                    task_version=run["task_version"],
                    work_type=run["work_type"],
                    complexity=run["complexity"],
                    status="approved" if decision == "approved" else "rejected",
                    summary=f"Approval {decision} by {auth.actor}{ticket_note}",
                )
            self.journal.emit(
                str(uuid4()),
                "approval_" + decision,
                "confirmed",
                {
                    "approval_id": approval_id,
                    "run_id": updated["run_id"],
                    "actor": auth.actor,
                    **({"followup_ticket": followup["ticket_key"]} if followup.get("ticket_key") else {}),
                    **({"resumed_ticket": resumed} if resumed else {}),
                },
                project_id=updated["project_id"],
                run_id=updated["run_id"],
            )
            result: dict[str, Any] = {"approval": updated}
            if followup.get("ticket_key"):
                result["followup_ticket"] = followup["ticket_key"]
                if followup.get("ticket_url"):
                    result["followup_ticket_url"] = followup["ticket_url"]
            if resumed:
                result["resumed_ticket"] = resumed
            return result

        return self._run_idempotent(f"approval:{approval_id}:{decision}", idempotency_key, _do)

    def release_quarantine(
        self,
        auth: AuthContext,
        project_id: str,
        task_key: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self._require_scope(auth, "control")

        def _do() -> dict[str, Any]:
            rs = self.receipt_stores.get(project_id)
            if rs is None:
                raise NotFoundError(f"receipt store not found for project: {project_id}")
            released = rs.release_quarantine(task_key)
            self.journal.emit(
                str(uuid4()),
                "quarantine_release",
                "confirmed",
                {"project_id": project_id, "task_key": task_key, "released": released, "actor": auth.actor},
                project_id=project_id,
                task_key=task_key,
            )
            return {"project_id": project_id, "task_key": task_key, "released": released}

        return self._run_idempotent(f"quarantine:{project_id}:{task_key}", idempotency_key, _do)
