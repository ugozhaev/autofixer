from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import AutonomyPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.workflows.supervisor import SupervisorEngine


class TestSupervisor(unittest.TestCase):
    def test_supervisor_recovers_stale_runs_auto_routes_mcp_unblocks_and_tickets_self_repair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)

                tr_app = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", progress="IN PROGRESS")
                tr_self = TrackerConfig(board_id="b-self", type="memory", todo="TO DO", progress="IN PROGRESS")
                board_app = InMemoryTracker(tr_app)
                board_app.seed(Task(board_id="b-app", key="APP-1", version=1, title="Bug 1", description="d", status="IN PROGRESS"))
                board_app.seed(Task(board_id="b-app", key="APP-2", version=1, title="Bug 2", description="d", status="IN PROGRESS"))
                board_self = InMemoryTracker(tr_self)

                prof_app = ProjectProfile(
                    id="app",
                    mode="standard",
                    autonomy=AutonomyPolicy(auto_mcp_readonly=True),
                    tracker=tr_app,
                    repos={"svc": RepoConfig(alias="svc", path=root / "svc", edit_paths=("src/**",))},
                )
                prof_self = ProjectProfile(
                    id="autofixer-self",
                    mode="self_repair",
                    tracker=tr_self,
                    repos={"core": RepoConfig(alias="core", path=root / "core", edit_paths=("autofixer/**",))},
                )

                # 1. Seed a stale running run (>20 min old)
                store.upsert_run(
                    run_id="run-stale",
                    project_id="app",
                    board_id="b-app",
                    task_key="APP-0",
                    task_version=1,
                    status="running",
                )
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                with store._lock:
                    store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (old_ts, "run-stale"))
                    store._conn.commit()

                # 2. Seed two pending mcp_capability_needed approvals (should consolidate into ONE follow-up ticket)
                store.upsert_run(run_id="run-1", project_id="app", board_id="b-app", task_key="APP-1", task_version=1, status="awaiting_approval")
                store.upsert_run(run_id="run-2", project_id="app", board_id="b-app", task_key="APP-2", task_version=1, status="awaiting_approval")
                store.create_approval("ap-mcp-1", "run-1", "app", "mcp_capability_needed", {"task_key": "APP-1", "missing_mcp_capabilities": ["field A"]})
                store.create_approval("ap-mcp-2", "run-2", "app", "mcp_capability_needed", {"task_key": "APP-2", "missing_mcp_capabilities": ["field B"]})

                # Also seed one Level-2 approval (risk_path) that MUST NOT be auto-approved and MUST notify once
                store.create_approval("ap-risk-1", "run-1", "app", "risk_path", {"task_key": "APP-1", "risk_paths": ["svc/auth/login.py"]})

                # 3. Seed 2 recurring engine failures -> should trigger 1 self-repair ticket with cooldown dedup
                journal.emit(str(uuid4()), "edit", "rejected", {"error": "stale explorer context hash"}, project_id="app", run_id="run-1", task_key="APP-1", attempt=1)
                journal.emit(str(uuid4()), "edit", "rejected", {"error": "stale explorer context hash"}, project_id="app", run_id="run-2", task_key="APP-2", attempt=1)

                created_tickets: list[tuple[str, str]] = []
                alerts: list[str] = []

                def intake_handler(source, actor, project_id, text, **kw):
                    tracker = board_app if project_id == "app" else board_self
                    t = tracker.create_task(title=text.splitlines()[0][:80], description=text, task_type=kw.get("task_type", "Task"))
                    created_tickets.append((project_id, t.key))
                    return {"ticket_key": t.key}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_app, prof_self],
                    trackers_by_board={"b-app": board_app, "b-self": board_self},
                    intake_handler=intake_handler,
                    notify_fn=alerts.append,
                )

                # Dry-run mutates nothing
                dry = sup.sweep(apply=False)
                self.assertEqual(len(dry["stale_runs"]), 1)
                self.assertEqual(len(dry["mcp_followups"]), 1)
                self.assertEqual(len(dry["self_repair_tickets"]), 1)
                self.assertEqual(created_tickets, [])
                self.assertEqual(alerts, [])

                # Apply executes Level-1 actions and sends deduplicated Level-2 alert
                res = sup.sweep(apply=True)
                self.assertEqual(store.get_run("run-stale")["status"], "failed")
                self.assertEqual(len(res["mcp_followups"]), 1)
                mcp_key = res["mcp_followups"][0]["ticket_key"]
                self.assertTrue(mcp_key)
                self.assertEqual(store.get_approval("ap-mcp-1")["status"], "approved")
                self.assertEqual(store.get_approval("ap-mcp-2")["status"], "approved")
                self.assertEqual(store.get_approval("ap-risk-1")["status"], "pending")
                self.assertEqual(len(res["self_repair_tickets"]), 1)
                self.assertTrue(res["self_repair_tickets"][0]["ticket_key"])
                self.assertEqual(len(alerts), 1)
                self.assertIn("ap-risk-1", alerts[0])

                # Dependencies recorded for both APP-1 and APP-2 on mcp_key
                deps = store.list_dependencies(status="waiting", project_id="app")
                self.assertEqual({d["blocked_key"] for d in deps}, {"APP-1", "APP-2"})
                self.assertTrue(all(d["blocker_key"] == mcp_key for d in deps))

                # Second sweep does not duplicate self-repair ticket or repeat alert
                res2 = sup.sweep(apply=True)
                self.assertEqual(res2["self_repair_tickets"], [])
                self.assertEqual(res2["notifications"], [])
                self.assertEqual(len(alerts), 1)

                # Once blocker ticket is moved to DONE, supervisor unblocks APP-1 and APP-2 back to TO DO
                blocker_task = board_app.get_task(mcp_key)
                board_app.transition(blocker_task, "DONE", idempotency_key="done-1")
                res3 = sup.sweep(apply=True)
                self.assertEqual({u["blocked_key"] for u in res3["unblocked_tasks"]}, {"APP-1", "APP-2"})
                self.assertEqual(board_app.get_task("APP-1").status, "TO DO")
                self.assertEqual(board_app.get_task("APP-2").status, "TO DO")
                self.assertEqual(store.list_dependencies(status="waiting", project_id="app"), [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
