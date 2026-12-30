from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from autofixer.core.budgets import (
    BudgetExceeded,
    BudgetManager,
    ConcurrencyLimitReached,
    GlobalLimits,
    KillSwitchActive,
    is_task_stale,
    order_tasks_fresh_first,
)
from autofixer.core.lease import LeaseError, LocalLease, Superseded
from autofixer.core.models import BacklogPolicy, BudgetPolicy, Task
from autofixer.core.receipts import save_json
from autofixer.observability.store import StateStore
from unittest.mock import patch


class TestLeaseAndBudgets(unittest.TestCase):
    def test_local_lease_excludes_second_worker_and_detects_superseding(self):
        with tempfile.TemporaryDirectory() as tmp:
            lease_dir = Path(tmp) / "leases"
            l1 = LocalLease(lease_dir)
            l2 = LocalLease(lease_dir)
            t1, t2 = str(uuid4()), str(uuid4())
            try:
                e1 = l1.acquire("board1:TASK-7", t1)
                self.assertEqual(e1, 1)
                self.assertTrue(l1.owned("board1:TASK-7"))
                with self.assertRaises(LeaseError):
                    l2.acquire("board1:TASK-7", t2)
                l1.close()

                # Re-acquire with same token and previous epoch succeeds
                e2 = l1.acquire("board1:TASK-7", t1, previous=e1)
                self.assertEqual(e2, 2)
                l1.close()

                # New owner takes over
                e3 = l2.acquire("board1:TASK-7", t2)
                self.assertEqual(e3, 3)
                l2.close()

                # Stale owner trying to resume with old token/epoch is superseded
                with self.assertRaises(Superseded):
                    l1.acquire("board1:TASK-7", t1, previous=e2)
            finally:
                l1.close()
                l2.close()

    def test_local_lease_tolerates_corrupted_meta_and_save_json_cleans_tmp_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lease_dir = root / "leases"
            lease = LocalLease(lease_dir)
            t1 = str(uuid4())
            try:
                e1 = lease.acquire("board1:TASK-8", t1)
                self.assertEqual(e1, 1)
                self.assertTrue(lease.has_any_held())
                meta_path = lease_dir / "board1__TASK-8.lease.json"
                # Simulate truncated/corrupted metadata file (e.g. ENOSPC / power cut)
                meta_path.write_text("{truncated", encoding="utf-8")
                self.assertFalse(lease.owned("board1:TASK-8"))
                lease.close()
                self.assertFalse(lease.has_any_held())

                # Re-acquiring with previous fails closed as Superseded, while fresh acquire recovers cleanly
                with self.assertRaises(Superseded):
                    lease.acquire("board1:TASK-8", t1, previous=1)
                e_fresh = lease.acquire("board1:TASK-8", str(uuid4()))
                self.assertEqual(e_fresh, 1)
                self.assertTrue(lease.owned("board1:TASK-8"))
            finally:
                lease.close()

            # save_json must unlink its temp file if os.replace / write fails
            target = root / "out" / "receipt.json"
            with patch("autofixer.core.receipts.os.replace", side_effect=OSError("No space left on device")):
                with self.assertRaises(OSError):
                    save_json(target, {"status": "publishing"})
            leftovers = list((root / "out").iterdir())
            self.assertEqual(leftovers, [])

            # StateStore configures SQLite busy_timeout
            store = StateStore(root / "state.db")
            try:
                busy_ms = int(store._conn.execute("PRAGMA busy_timeout;").fetchone()[0])
                self.assertGreaterEqual(busy_ms, 30000)
            finally:
                store.close()

            # check_disk_space passes under normal threshold and fails closed under unreachable threshold
            from autofixer.core.budgets import check_disk_space

            ok_disk = check_disk_space(root, min_state_mb=1, min_temp_mb=1)
            self.assertTrue(ok_disk["ok"])
            self.assertGreaterEqual(len(ok_disk["checks"]), 1)

            low_disk = check_disk_space(root, min_state_mb=10**9, min_temp_mb=1)
            self.assertFalse(low_disk["ok"])
            self.assertIn("LOW", low_disk["detail"])

    def test_budgets_concurrency_and_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                mgr = BudgetManager(store, GlobalLimits(max_concurrency=2, daily_tokens=500, daily_cost_usd=5.0))
                policy = BudgetPolicy(max_tokens_per_task=200, max_cost_usd_per_task=1.5, daily_tokens=300, daily_cost_usd=3.0)

                mgr.check_allowed("p1", policy, run_id="r1", estimated_tokens=100, estimated_cost_usd=0.5)
                mgr.record_usage("p1", "r1", tokens=150, cost_usd=1.0)

                # Task limit exceeded
                with self.assertRaises(BudgetExceeded):
                    mgr.check_allowed("p1", policy, run_id="r1", estimated_tokens=60, estimated_cost_usd=0.1)

                # Project daily limit exceeded on new run
                mgr.record_usage("p1", "r2", tokens=140, cost_usd=1.0)
                with self.assertRaises(BudgetExceeded):
                    mgr.check_allowed("p1", policy, run_id="r3", estimated_tokens=20, estimated_cost_usd=0.1)

                # Kill-switch blocks immediately
                mgr.pause("p2", reason="incident")
                with self.assertRaises(KillSwitchActive):
                    mgr.check_allowed("p2", policy)
                mgr.resume("p2")
                mgr.check_allowed("p2", policy)

                # Concurrency caps enforced
                with mgr.acquire_slot("p2", 1):
                    with self.assertRaises(ConcurrencyLimitReached):
                        with mgr.acquire_slot("p2", 1):
                            pass
            finally:
                store.close()

    def test_fresh_first_ordering_backlog_quotas_and_sqlite_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE runs (run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, board_id TEXT NOT NULL, "
                "task_key TEXT NOT NULL, task_version INTEGER NOT NULL, work_type TEXT NOT NULL, "
                "complexity TEXT NOT NULL, status TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '', "
                "repos_json TEXT NOT NULL DEFAULT '{}', pr_urls_json TEXT NOT NULL DEFAULT '{}', "
                "diff_text TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                "tokens_used INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0.0, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE budget_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, "
                "project_id TEXT NOT NULL, run_id TEXT NOT NULL, tokens INTEGER NOT NULL, "
                "cost_usd REAL NOT NULL, recorded_at TEXT NOT NULL)"
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            try:
                mgr = BudgetManager(store)
                now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
                old_t = Task(board_id="b", key="OLD-1", version=1, title="Old", description="D", status="TO DO", created_at="2026-10-01T00:00:00Z")
                old_newer = Task(board_id="b", key="OLD-2", version=1, title="OldNewer", description="D", status="TO DO", created_at="2026-11-15T00:00:00Z")
                fresh_older = Task(board_id="b", key="NEW-1", version=1, title="New1", description="D", status="TO DO", created_at="2026-12-25T00:00:00Z")
                fresh_t = Task(board_id="b", key="NEW-2", version=1, title="New2", description="D", status="TO DO", created_at="2026-12-26T00:00:00Z")
                self.assertTrue(is_task_stale(old_t, 14, now=now))
                self.assertFalse(is_task_stale(fresh_t, 14, now=now))

                ordered = order_tasks_fresh_first([old_t, fresh_older, old_newer, fresh_t], 14, now=now)
                self.assertEqual([t.key for t in ordered], ["NEW-2", "NEW-1", "OLD-2", "OLD-1"])

                bpol = BacklogPolicy(stale_after_days=14, skip_task_types=("Epic",))
                self.assertEqual(bpol.stale_after_days, 14)
                store.upsert_run(
                    run_id="r-b1", project_id="p1", board_id="b", task_key="OLD-1", task_version=1,
                    status="published", cost_usd=1.0, is_backlog=True,
                )
                row = store.get_run("r-b1")
                self.assertIsNotNone(row)
                self.assertTrue(row["is_backlog"])
            finally:
                store.close()

    def test_runtime_project_limit_overrides_and_model_usage_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                mgr = BudgetManager(store, GlobalLimits(max_concurrency=4, daily_tokens=1_000_000, daily_cost_usd=100.0))
                base_policy = BudgetPolicy(max_tokens_per_task=50_000, max_cost_usd_per_task=2.0, daily_tokens=100_000, daily_cost_usd=10.0)

                mgr.record_usage(
                    "p1", "r1", tokens=40_000, cost_usd=11.0,
                    model="gemini-neon", provider="agy", tier="medium", stage="edit",
                    input_tokens=30_000, output_tokens=10_000,
                )
                self.assertFalse(mgr.has_daily_headroom("p1", base_policy))
                with self.assertRaises(BudgetExceeded):
                    mgr.check_allowed("p1", base_policy, run_id="r2")

                # Operator raises daily_cost_usd & max_concurrency at runtime -> immediately allowed
                ov = mgr.set_project_limit_overrides("p1", {"daily_cost_usd": 30.0, "max_concurrency": 2})
                self.assertEqual(ov["daily_cost_usd"], 30.0)
                self.assertEqual(ov["max_concurrency"], 2)
                self.assertTrue(mgr.has_daily_headroom("p1", base_policy))
                mgr.check_allowed("p1", base_policy, run_id="r2")
                with mgr.acquire_slot("p1", 1):
                    with mgr.acquire_slot("p1", 1):
                        pass

                # Disallowed or invalid limit fields rejected
                with self.assertRaises(ValueError):
                    mgr.set_project_limit_overrides("p1", {"edit_paths": ["**"]})
                with self.assertRaises(ValueError):
                    mgr.set_project_limit_overrides("p1", {"daily_cost_usd": -5})

                # Reset restores baseline
                mgr.reset_project_limit_overrides("p1")
                self.assertEqual(mgr.get_project_limit_overrides("p1"), {})
                self.assertFalse(mgr.has_daily_headroom("p1", base_policy))
            finally:
                store.close()

    def test_dialog_session_storage_and_cost_analytics_attribution(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                mgr = BudgetManager(store, GlobalLimits(max_concurrency=4, daily_tokens=1_000_000, daily_cost_usd=100.0))
                s_task = store.create_dialog_session(
                    session_id="dlg-task-1",
                    project_id="p1",
                    task_key="TASK-42",
                    agent_key="claude",
                    workspace_root="/tmp/p1",
                    terminal_id="t10",
                )
                self.assertEqual(s_task["status"], "active")
                s_proj = store.create_dialog_session(
                    session_id="dlg-proj-1",
                    project_id="p1",
                    task_key="",
                    agent_key="codex",
                    workspace_root="/tmp/p1",
                    terminal_id="t11",
                )

                mgr.record_usage(
                    "p1", "dialog:dlg-task-1", tokens=1500, cost_usd=0.05,
                    model="claude-sonnet-4", provider="claude", tier="interactive", stage="interactive_dialog",
                    input_tokens=1000, output_tokens=500,
                )
                store.update_dialog_session_sync(
                    "dlg-task-1",
                    delta_tokens=1500, delta_input_tokens=1000, delta_output_tokens=500,
                    delta_cost_usd=0.05, last_model="claude-sonnet-4",
                )
                mgr.record_usage(
                    "p1", "dialog:dlg-proj-1", tokens=2000, cost_usd=0.02,
                    model="gpt-6-codex", provider="codex", tier="interactive", stage="interactive_dialog",
                    input_tokens=1600, output_tokens=400,
                )
                store.update_dialog_session_sync(
                    "dlg-proj-1",
                    delta_tokens=2000, delta_input_tokens=1600, delta_output_tokens=400,
                    delta_cost_usd=0.02, last_model="gpt-6-codex", close=True,
                )

                by_task_sum = store.sum_dialog_usage_by_task(project_id="p1")
                self.assertEqual(by_task_sum[("p1", "TASK-42")][0], 1500)
                self.assertAlmostEqual(by_task_sum[("p1", "TASK-42")][1], 0.05, places=6)
                self.assertNotIn(("p1", ""), by_task_sum)

                costs = store.get_cost_analytics(project_id="p1")
                self.assertAlmostEqual(costs["totals"]["cost_usd"], 0.07, places=6)
                task_map = {t["task_key"]: t for t in costs["by_task"]}
                self.assertIn("TASK-42", task_map)
                self.assertAlmostEqual(task_map["TASK-42"]["cost_usd"], 0.05, places=6)
                self.assertIn("(project dialog)", task_map)
                self.assertAlmostEqual(task_map["(project dialog)"]["cost_usd"], 0.02, places=6)
                self.assertEqual(store.get_dialog_session(s_proj["session_id"])["status"], "closed")
            finally:
                store.close()

    def test_task_queue_controls_priority_ordering_and_hold_exclusion(self):
        from datetime import datetime, timezone
        from autofixer.core.budgets import order_tasks_with_queue_controls
        from autofixer.core.models import Task

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                now = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
                t_old = Task(board_id="b1", key="T-OLD", version=1, title="Old", description="", status="TO DO", created_at="2026-10-01T00:00:00Z")
                t_fresh1 = Task(board_id="b1", key="T-1", version=1, title="Fresh 1", description="", status="TO DO", created_at="2026-12-27T00:00:00Z")
                t_fresh2 = Task(board_id="b1", key="T-2", version=1, title="Fresh 2", description="", status="TO DO", created_at="2026-12-27T01:00:00Z")
                t_fresh3 = Task(board_id="b1", key="T-3", version=1, title="Fresh 3", description="", status="TO DO", created_at="2026-12-27T02:00:00Z")

                # Secret in reason rejected; PII redacted
                with self.assertRaises(ValueError):
                    store.upsert_task_queue_control(board_id="b1", task_key="T-1", held=True, reason="token=ghp_123456789012345678901234567890123456")
                with self.assertRaises(ValueError):
                    store.upsert_task_queue_control(board_id="b1", task_key="T-1", priority=5000)

                c_hold = store.upsert_task_queue_control(board_id="b1", task_key="T-1", project_id="p1", held=True, reason="Wait for user@example.com")
                self.assertTrue(c_hold["held"])
                self.assertNotIn("user@example.com", c_hold["reason"])
                store.upsert_task_queue_control(board_id="b1", task_key="T-OLD", project_id="p1", priority=20)
                store.upsert_task_queue_control(board_id="b1", task_key="T-2", project_id="p1", priority=-10)

                controls = store.get_queue_controls_for_board("b1")
                ordered = order_tasks_with_queue_controls([t_old, t_fresh1, t_fresh2, t_fresh3], 14, controls, now=now)
                # T-1 held (skipped), T-OLD boosted (+20) first, T-3 normal (0) second, T-2 demoted (-10) last
                self.assertEqual([t.key for t in ordered], ["T-OLD", "T-3", "T-2"])

                # Unhold clears reason and restores T-1
                c_unhold = store.upsert_task_queue_control(board_id="b1", task_key="T-1", held=False)
                self.assertFalse(c_unhold["held"])
                self.assertEqual(c_unhold["reason"], "")

                # Pending board queue snapshot replaces cleanly and strips secret titles
                store.replace_board_queue_items("b1", [
                    {"task_key": "T-1", "title": "Safe title", "status": "TO DO", "ticket_url": "https://example.test/T-1"},
                    {"task_key": "T-2", "title": "secret ghp_123456789012345678901234567890123456", "status": "TO DO", "ticket_url": "javascript:alert(1)"},
                ])
                snap = store.list_board_queue_items(board_id="b1")
                self.assertEqual(len(snap), 2)
                self.assertEqual(snap[0]["title"], "Safe title")
                self.assertEqual(snap[1]["title"], "")
                self.assertEqual(snap[1]["ticket_url"], "")
            finally:
                store.close()

    def test_sprint_id_migration_and_board_sprints_persistence(self):
        from autofixer.core.models import SprintInfo

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            store = StateStore(db)
            try:
                store.upsert_run(
                    run_id="r-sp-1",
                    project_id="p1",
                    board_id="b-sp",
                    task_key="T-1",
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="merged",
                    sprint_id="sp-1",
                )
                self.assertEqual(store.get_run("r-sp-1")["sprint_id"], "sp-1")
                store.sync_task_board_state("p1", "T-1", board_status="DONE", sprint_id="sp-2")
                self.assertEqual(store.get_run("r-sp-1")["sprint_id"], "sp-2")
                store.upsert_board_sprints(
                    "b-sp",
                    [
                        SprintInfo(id="sp-1", name="Sprint 1", status="closed", start_day="2026-12-21", end_day="2026-12-27"),
                        SprintInfo(id="sp-2", name="Sprint 2", status="active", start_day="2026-12-28", end_day="2027-01-03"),
                    ],
                )
                by_board = store.list_board_sprints(board_id="b-sp")
                self.assertEqual({s["sprint_id"]: s["status"] for s in by_board["b-sp"]}, {"sp-1": "closed", "sp-2": "active"})
            finally:
                store.close()

    def test_dependency_order_and_blocked_exclusion_in_queue(self):
        from autofixer.core.budgets import enforce_dependency_order, order_tasks_with_queue_controls

        # Even if dependent T-2 has higher manual priority, blocker T-1 must precede T-2
        ordered = enforce_dependency_order(["T-2", "T-3", "T-1"], [("T-1", "T-2")])
        self.assertLess(ordered.index("T-1"), ordered.index("T-2"))

        t1 = Task(board_id="b1", key="T-1", version=1, title="Blocker", description="", status="TO DO")
        t2 = Task(board_id="b1", key="T-2", version=1, title="Dependent", description="", status="TO DO")
        t3 = Task(board_id="b1", key="T-3", version=1, title="Free", description="", status="TO DO")
        res = order_tasks_with_queue_controls(
            [t2, t1, t3],
            14,
            {"T-2": {"priority": 100}},
            blocked_keys={"T-2"},
        )
        self.assertEqual([t.key for t in res], ["T-1", "T-3"])

    def test_update_idea_ticket_and_single_board_queue_item_upsert(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                idea = store.add_idea("idea-1", "web-ui", "op", "Fix filter crash")
                self.assertEqual(idea["status"], "inbox")
                updated = store.update_idea_ticket("idea-1", project_id="proj-a", ticket_key="PRJ-42")
                self.assertIsNotNone(updated)
                assert updated is not None
                self.assertEqual(updated["project_id"], "proj-a")
                self.assertEqual(updated["ticket_key"], "PRJ-42")
                self.assertEqual(updated["status"], "ticketed")

                store.replace_board_queue_items(
                    "b-1",
                    [{"task_key": "PRJ-1", "title": "Existing", "status": "TO DO", "board_position": 0}],
                )
                store.upsert_board_queue_item(
                    "b-1",
                    {"task_key": "PRJ-42", "title": "Fix filter crash", "status": "TO DO", "ticket_url": "https://example.test/PRJ-42"},
                )
                items = store.list_board_queue_items(board_id="b-1")
                self.assertEqual([i["task_key"] for i in items], ["PRJ-1", "PRJ-42"])
                self.assertEqual(items[1]["ticket_url"], "https://example.test/PRJ-42")
            finally:
                store.close()

    def test_timing_columns_migration_and_statistics_analytics(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_stats.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE runs (run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, board_id TEXT NOT NULL, "
                "task_key TEXT NOT NULL, task_version INTEGER NOT NULL, work_type TEXT NOT NULL, "
                "complexity TEXT NOT NULL, status TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '', "
                "repos_json TEXT NOT NULL DEFAULT '{}', pr_urls_json TEXT NOT NULL DEFAULT '{}', "
                "diff_text TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '', "
                "tokens_used INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0.0, updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE budget_usage (id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, "
                "project_id TEXT NOT NULL, run_id TEXT NOT NULL, tokens INTEGER NOT NULL, "
                "cost_usd REAL NOT NULL, recorded_at TEXT NOT NULL)"
            )
            conn.commit()
            conn.close()

            store = StateStore(db_path)
            try:
                day = "2026-12-28"
                # 1. Exact timed run (merged) across two active segments (simulating approval pause excluded)
                store.upsert_run(
                    run_id="r-exact",
                    project_id="proj-a",
                    board_id="b1",
                    task_key="TASK-1",
                    task_version=1,
                    work_type="bug",
                    complexity="medium",
                    status="awaiting_approval",
                    task_title="Exact timed fix",
                    started_at=f"{day}T08:00:00Z",
                    duration_seconds_delta=30.0,
                )
                store.upsert_run(
                    run_id="r-exact",
                    project_id="proj-a",
                    board_id="b1",
                    task_key="TASK-1",
                    task_version=1,
                    work_type="bug",
                    complexity="medium",
                    status="merged",
                    duration_seconds_delta=45.0,
                )
                store.add_budget_usage(
                    day, "proj-a", "r-exact", 2000, 1.50,
                    model="model-strong", provider="prov-a", tier="high", stage="edit",
                    input_tokens=1500, output_tokens=500, duration_ms=12000,
                )
                store.finalize_run_metrics("r-exact", duration_seconds_delta=5.0, tokens_used=2000, cost_usd=1.50)
                exact_row = store.get_run("r-exact")
                assert exact_row is not None
                self.assertEqual(exact_row["started_at"], f"{day}T08:00:00Z")
                self.assertAlmostEqual(exact_row["duration_seconds"], 80.0, places=3)
                self.assertTrue(bool(exact_row["finished_at"]))

                # 2. Historical run (duration_seconds=0) with 120s exec events + pr_merged and dialog_chat 4h later
                store.upsert_run(
                    run_id="r-hist",
                    project_id="proj-a",
                    board_id="b1",
                    task_key="TASK-2",
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="failed",
                    task_title="Historical run",
                    started_at=f"{day}T09:00:00Z",
                )
                for eid, stage, state, ts in (
                    ("e-h1", "plan", "confirmed", f"{day}T09:00:00Z"),
                    ("e-h2", "edit", "confirmed", f"{day}T09:01:30Z"),
                    ("e-h3", "verify", "rejected", f"{day}T09:02:00Z"),
                    ("e-h4", "pr_merged", "confirmed", f"{day}T13:02:00Z"),
                    ("e-h5", "task_dialog", "confirmed", f"{day}T15:02:00Z"),
                ):
                    store.insert_event(
                        {
                            "event_id": eid,
                            "schema_version": 1,
                            "operation_id": "op-hist",
                            "project_id": "proj-a",
                            "run_id": "r-hist",
                            "component": "worker",
                            "stage": stage,
                            "state": state,
                            "task_key": "TASK-2",
                            "task_version": 1,
                            "attempt": 1,
                            "occurred_at": ts,
                            "details": {},
                        }
                    )
                # Legacy usage row (empty model/stage) + dialog_chat row 4h later on same run_id
                store._conn.execute(
                    "INSERT INTO budget_usage(day, project_id, run_id, tokens, cost_usd, model, provider, tier, stage, input_tokens, output_tokens, duration_ms, recorded_at) "
                    "VALUES(?, ?, ?, ?, ?, '', '', '', '', 0, 0, 0, ?)",
                    (day, "proj-a", "r-hist", 1000, 0.50, f"{day}T09:01:00Z"),
                )
                store._conn.execute(
                    "INSERT INTO budget_usage(day, project_id, run_id, tokens, cost_usd, model, provider, tier, stage, input_tokens, output_tokens, duration_ms, recorded_at) "
                    "VALUES(?, ?, ?, ?, ?, 'model-fast', 'prov-b', 'triage', 'dialog_chat', 200, 100, 800, ?)",
                    (day, "proj-a", "r-hist", 300, 0.10, f"{day}T13:30:00Z"),
                )
                store._conn.commit()

                # 3. Zero-cost run on second project
                store.upsert_run(
                    run_id="r-zero",
                    project_id="proj-b",
                    board_id="b2",
                    task_key="B-1",
                    task_version=1,
                    work_type="chore",
                    complexity="low",
                    status="skipped_type",
                    started_at=f"{day}T10:00:00Z",
                    duration_seconds_delta=2.0,
                )

                # 4. Interactive dialog session (30m open window) must be separated from autonomous run duration
                store.create_dialog_session(
                    session_id="dlg-s1",
                    project_id="proj-a",
                    task_key="TASK-1",
                    agent_key="claude",
                )
                store._conn.execute(
                    "UPDATE dialog_sessions SET started_at = ?, closed_at = ?, status = 'closed' WHERE session_id = 'dlg-s1'",
                    (f"{day}T11:00:00Z", f"{day}T11:30:00Z"),
                )
                store._conn.commit()
                store.add_budget_usage(
                    day, "proj-a", "dialog:dlg-s1", 500, 0.40,
                    model="claude-sonnet", provider="claude", tier="interactive", stage="interactive_dialog",
                    input_tokens=400, output_tokens=100,
                )

                stats = store.get_statistics(since_day=day)
                totals = stats["totals"]
                self.assertAlmostEqual(totals["cost_usd"], 2.50, places=6)
                self.assertEqual(totals["runs_count"], 3)
                self.assertEqual(totals["tasks_count"], 3)
                self.assertEqual(totals["completed_tasks_count"], 1)
                self.assertEqual(totals["failed_runs_count"], 1)
                self.assertAlmostEqual(totals["duration_seconds"], 202.0, places=1)  # 80 + 120 + 2
                self.assertEqual(totals["duration_estimated_runs"], 1)
                self.assertAlmostEqual(totals["dialog_cost_usd"], 0.50, places=6)  # 0.10 dialog_chat + 0.40 interactive
                self.assertAlmostEqual(totals["dialog_duration_seconds"], 1800.0, places=1)
                self.assertEqual(totals["dialog_sessions_count"], 1)

                # Project scoping isolates proj-a cleanly
                pa = store.get_statistics(since_day=day, project_id="proj-a")
                self.assertEqual(pa["totals"]["runs_count"], 2)
                self.assertEqual(pa["totals"]["tasks_count"], 2)
                self.assertAlmostEqual(pa["totals"]["duration_seconds"], 200.0, places=1)
                self.assertAlmostEqual(pa["totals"]["success_rate_pct"], 50.0, places=1)  # 1 merged / 2 terminal

                task_map = {t["task_key"]: t for t in pa["by_task"]}
                self.assertAlmostEqual(task_map["TASK-1"]["duration_seconds"], 80.0, places=1)
                self.assertFalse(task_map["TASK-1"]["duration_estimated"])
                self.assertAlmostEqual(task_map["TASK-2"]["duration_seconds"], 120.0, places=1)
                self.assertTrue(task_map["TASK-2"]["duration_estimated"])

                # Legacy model & stage buckets preserved transparently
                self.assertTrue(any(m["legacy"] and m["model"] == "(legacy)" for m in pa["by_model"]))
                self.assertTrue(any(s["legacy"] and s["stage"] == "(legacy)" for s in pa["by_stage"]))
                self.assertIn("skipped_type", {s["status"] for s in stats["by_status"]})
                # Alias returns identical structure
                self.assertEqual(store.get_cost_analytics(since_day=day, project_id="proj-a"), pa)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
