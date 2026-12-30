from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autofixer.cli import _run_poll_cycle, main as cli_main
from autofixer.core.budgets import BudgetManager
from autofixer.core.models import ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.llm.router import ModelCatalog
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.trackers.poller import MultiBoardPoller


class TestCliWiring(unittest.TestCase):
    def test_cli_status_and_validate_profile(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            rc1 = cli_main(["validate-profile", "--profile", str(root / "examples/profile.single-repo.toml")])
            rc2 = cli_main(["status", "--profile", str(root / "examples/profile.single-repo.toml"), "--state-dir", tmp])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)

    def test_poll_cycle_refuses_to_claim_when_disk_space_is_low(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            try:
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                tracker.seed(Task(board_id="b1", key="APP-1", version=1, title="Bug", description="", status="TO DO"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", tmp_p)},
                )
                poller = MultiBoardPoller([tracker])
                catalog = ModelCatalog.load(root / "examples/models.toml")
                with (
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                    patch(
                        "autofixer.cli.check_disk_space",
                        return_value={"ok": False, "checks": [], "detail": "state LOW (10 MB < 1024 MB)"},
                    ),
                ):
                    summary = _run_poll_cycle(
                        profiles=[profile],
                        poller=poller,
                        store=store,
                        journal=journal,
                        budgets=budgets,
                        state_dir=tmp_p,
                        apply=True,
                        catalog=catalog,
                    )
                self.assertIn("disk_low", summary)
                self.assertEqual(summary["processed"], [])
                self.assertEqual(tracker.get_task("APP-1").status, "TO DO")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
