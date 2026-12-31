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

    def test_poll_cycle_preserves_internal_work_type_for_bound_task(self):
        from autofixer.workflows.engine import WorkflowOutcome

        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            try:
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                tracker.seed(
                    Task(
                        board_id="b1",
                        key="APP-96",
                        version=4,
                        title="Новый инструмент",
                        description="",
                        status="TO DO",
                        task_type="Bug",
                    )
                )
                store.set_internal_task_stage(
                    "b1",
                    "APP-96",
                    "ready",
                    project_id="p1",
                    work_type="feature",
                    title="Новый инструмент",
                )
                p1 = ProjectProfile(id="p1", tracker=tracker.config, repos={"svc": RepoConfig("svc", tmp_p)})
                p2 = ProjectProfile(id="p2", tracker=tracker.config, repos={"svc": RepoConfig("svc", tmp_p)})
                poller = MultiBoardPoller([tracker])
                catalog = ModelCatalog.load(root / "examples/models.toml")
                seen_wt: list[str] = []

                def _fake_execute(_self, _profile, _task, **kwargs):
                    seen_wt.append(str(kwargs.get("work_type") or ""))
                    return WorkflowOutcome(run_id="r-96", status="published", summary="ok", attempts=1)

                with (
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.WorkflowEngine.execute", autospec=True, side_effect=_fake_execute),
                ):
                    summary = _run_poll_cycle(
                        profiles=[p1, p2],
                        poller=poller,
                        store=store,
                        journal=journal,
                        budgets=budgets,
                        state_dir=tmp_p,
                        apply=True,
                        catalog=catalog,
                    )
                self.assertEqual(len(summary["processed"]), 1)
                self.assertEqual(seen_wt, ["feature"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
