from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from autofixer.control.service import AuthContext, ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.core.models import (
    BacklogPolicy,
    ProjectProfile,
    RepoConfig,
    SprintInfo,
    SprintPolicy,
    Task,
    TrackerConfig,
)
from autofixer.messengers.base import IncomingMessage, MessengerGateway
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.workflows.sprints import build_sprint_summary, format_sprint_summary_text, refill_active_sprint


class TestSprintManagement(unittest.TestCase):
    def _make_profile(self, tmp: Path, *, refill: bool = True, min_tasks: int = 4, max_tasks: int = 6) -> ProjectProfile:
        repo = tmp / "app"
        repo.mkdir(exist_ok=True)
        return ProjectProfile(
            id="svc",
            repos={"app": RepoConfig(alias="app", path=repo, edit_paths=("src/**",))},
            tracker=TrackerConfig(
                board_id="b1",
                type="memory",
                todo="TO DO",
                progress="IN PROGRESS",
                review="CODE REVIEW",
                rework="REWORK",
                approval="APPROVAL",
            ),
            backlog=BacklogPolicy(stale_after_days=14, skip_task_types=("Epic",)),
            sprint=SprintPolicy(
                use_active_sprint=True,
                refill_enabled=refill,
                min_active_tasks=min_tasks,
                max_active_tasks=max_tasks,
                stalled_hours=24,
            ),
        )

    def test_refill_moves_exact_deficit_fresh_first_and_skips_epics_or_paused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                budgets = BudgetManager(store)
                profile = self._make_profile(root, refill=True, min_tasks=4, max_tasks=6)
                board = InMemoryTracker(profile.tracker, supports_sprints=True, use_active_sprint=True)
                board.set_active_sprint(
                    SprintInfo(id="sp-1", name="Sprint 28.12 - 03.01", status="active", start_day="2026-12-28", end_day="2027-01-03")
                )
                # 1 task already in active sprint -> deficit is 3
                board.seed(Task(board_id="b1", key="T-1", version=1, title="Active", description="D", status="TO DO", sprint_id="sp-1"))
                # Backlog: 1 epic (skip), 1 old task, 3 fresh tasks
                board.seed(Task(board_id="b1", key="T-EPIC", version=1, title="Epic", description="D", status="TO DO", task_type="Epic", created_at="2026-12-27T00:00:00Z"))
                board.seed(Task(board_id="b1", key="T-OLD", version=1, title="Old", description="D", status="TO DO", created_at="2026-09-01T00:00:00Z"))
                board.seed(Task(board_id="b1", key="T-NEW1", version=1, title="New 1", description="D", status="TO DO", created_at="2026-12-26T00:00:00Z"))
                board.seed(Task(board_id="b1", key="T-NEW2", version=1, title="New 2", description="D", status="TO DO", created_at="2026-12-26T01:00:00Z"))
                board.seed(Task(board_id="b1", key="T-NEW3", version=1, title="New 3", description="D", status="TO DO", created_at="2026-12-26T02:00:00Z"))

                # Paused project does not refill
                budgets.pause("svc", reason="maintenance")
                paused_res = refill_active_sprint(profile, board, budgets, dry_run=False)
                self.assertEqual(paused_res["moved"], [])
                self.assertEqual(paused_res["reason"], "project_paused")
                budgets.resume("svc")

                # Dry-run previews 3 fresh tasks without mutating board
                dry = refill_active_sprint(profile, board, budgets, dry_run=True)
                self.assertEqual(dry["moved"], ["T-NEW1", "T-NEW2", "T-NEW3"])
                self.assertEqual(len(board.list_active_sprint_tasks()), 1)

                # Apply moves exact 3 fresh tasks and skips Epic + Old
                applied = refill_active_sprint(profile, board, budgets, dry_run=False)
                self.assertEqual(applied["moved"], ["T-NEW1", "T-NEW2", "T-NEW3"])
                self.assertEqual(len(board.list_active_sprint_tasks()), 4)

                # Second call is a no-op once min_active_tasks satisfied
                second = refill_active_sprint(profile, board, budgets, dry_run=False)
                self.assertEqual(second["moved"], [])
                self.assertEqual(second["reason"], "capacity_satisfied")
            finally:
                store.close()

    def test_sprint_summary_stalled_detection_telegram_and_sprintless_tracker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                profile = self._make_profile(root)
                board = InMemoryTracker(profile.tracker, supports_sprints=True, use_active_sprint=True)
                board.set_active_sprint(
                    SprintInfo(id="sp-1", name="Sprint 28.12 - 03.01", status="active", start_day="2026-12-28", end_day="2027-01-03")
                )
                board.seed(
                    Task(
                        board_id="b1",
                        key="T-10",
                        version=1,
                        title="Waiting approval",
                        description="D",
                        status="APPROVAL",
                        sprint_id="sp-1",
                        updated_at="2026-12-25T00:00:00Z",
                    )
                )
                board.seed(
                    Task(
                        board_id="b1",
                        key="T-11",
                        version=1,
                        title="Fresh review",
                        description="D",
                        status="CODE REVIEW",
                        sprint_id="sp-1",
                        updated_at="2026-12-27T10:00:00Z",
                    )
                )

                now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
                summary = build_sprint_summary(profile, board, store, now=now)
                self.assertTrue(summary["supported"])
                self.assertEqual(summary["active_sprint"]["name"], "Sprint 28.12 - 03.01")
                self.assertEqual(len(summary["stalled"]), 1)
                self.assertEqual(summary["stalled"][0]["key"], "T-10")
                self.assertGreaterEqual(summary["stalled"][0]["stalled_hours"], 48)

                # Sprintless tracker returns clean supported=False
                plain_board = InMemoryTracker(profile.tracker, supports_sprints=False)
                unsup = build_sprint_summary(profile, plain_board, store, now=now)
                self.assertFalse(unsup["supported"])
                self.assertIn("not supported", format_sprint_summary_text([unsup]))

                # ControlService + Telegram /sprint command
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    sprint_handler=lambda action, pid, dry: {"ok": True, "items": [summary]},
                )
                status = service.get_sprint_status(AuthContext(actor="test", scope="read"), project_id="svc")
                self.assertEqual(len(status["items"]), 1)

                gw = MessengerGateway(service, allowed_user_ids={"1001"})
                reply = gw.handle(IncomingMessage(platform="telegram", user_id="1001", chat_id="1001", text="/sprint svc"))
                self.assertIsNotNone(reply)
                assert reply is not None
                self.assertIn("Sprint 28.12 - 03.01", reply)
                self.assertIn("T-10", reply)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
