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

    def test_poll_cycle_handles_vpn_preflight_outage_cleanly_and_resumes(self):
        from autofixer.llm.executor import VpnPreflightError
        from autofixer.workflows.engine import WorkflowOutcome

        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            try:
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                tracker.seed(Task(board_id="b1", key="APP-1", version=1, title="Bug", description="", status="TO DO"))
                profile = ProjectProfile(id="app", tracker=tracker.config, repos={"svc": RepoConfig("svc", tmp_p)})
                poller = MultiBoardPoller([tracker])
                catalog = ModelCatalog.load(root / "examples/models.toml")

                with (
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.AuthorExecutor.preflight", side_effect=VpnPreflightError("proxy unreachable")),
                ):
                    s1 = _run_poll_cycle(
                        profiles=[profile], poller=poller, store=store, journal=journal,
                        budgets=budgets, state_dir=tmp_p, apply=True, catalog=catalog,
                    )
                self.assertIn("vpn_unavailable", s1)
                self.assertEqual(s1["processed"], [])
                self.assertIsNotNone(store.get_flag("outage_alert:vpn"))

                # Once VPN recovers, next poll cycle clears outage flag and processes APP-1
                with (
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                    patch(
                        "autofixer.cli.WorkflowEngine.execute",
                        return_value=WorkflowOutcome(run_id="r-1", status="published", summary="ok", attempts=1),
                    ),
                ):
                    s2 = _run_poll_cycle(
                        profiles=[profile], poller=poller, store=store, journal=journal,
                        budgets=budgets, state_dir=tmp_p, apply=True, catalog=catalog,
                    )
                self.assertNotIn("vpn_unavailable", s2)
                self.assertEqual(len(s2["processed"]), 1)
                self.assertIsNone(store.get_flag("outage_alert:vpn"))
            finally:
                store.close()

    def test_poll_cycle_respects_global_llm_backoff_and_per_task_infra_backoff(self):
        from autofixer.core.resilience import clear_backoff_flag, record_backoff_failure
        from autofixer.workflows.engine import WorkflowOutcome

        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            try:
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                tracker.seed(Task(board_id="b1", key="APP-1", version=1, title="First", description="", status="TO DO"))
                tracker.seed(Task(board_id="b1", key="APP-2", version=1, title="Second", description="", status="TO DO"))
                profile = ProjectProfile(id="app", tracker=tracker.config, repos={"svc": RepoConfig("svc", tmp_p)})
                poller = MultiBoardPoller([tracker])
                catalog = ModelCatalog.load(root / "examples/models.toml")

                # Global LLM backoff pauses all claiming
                record_backoff_failure(store, "infra_backoff:llm", reason="provider quota", kind="transient_infra")
                with (
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                ):
                    s_glob = _run_poll_cycle(
                        profiles=[profile], poller=poller, store=store, journal=journal,
                        budgets=budgets, state_dir=tmp_p, apply=True, catalog=catalog,
                    )
                self.assertIn("llm_backoff", s_glob)
                self.assertEqual(s_glob["processed"], [])

                # Clear global backoff, set per-task backoff on APP-1 -> APP-2 gets processed instead
                clear_backoff_flag(store, "infra_backoff:llm")
                record_backoff_failure(store, "infra_backoff:app:APP-1", reason="staging down")
                claimed_keys: list[str] = []

                def _fake_exec(_self, _p, t, **_kw):
                    claimed_keys.append(t.key)
                    return WorkflowOutcome(run_id="r-2", status="published", summary="ok", attempts=1)

                with (
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                    patch("autofixer.cli.WorkflowEngine.execute", autospec=True, side_effect=_fake_exec),
                ):
                    s_per = _run_poll_cycle(
                        profiles=[profile], poller=poller, store=store, journal=journal,
                        budgets=budgets, state_dir=tmp_p, apply=True, catalog=catalog,
                    )
                self.assertEqual(claimed_keys, ["APP-2"])
                self.assertEqual(len(s_per["processed"]), 1)
            finally:
                store.close()

    def test_shared_board_skip_saves_work_type_and_product_project_and_sync_maps_task_types(self):
        from autofixer.core.models import TriageDecision

        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            try:
                # 1) sync_external_task derives initial work_type from task_type instead of always defaulting to 'bug'
                r_story = store.sync_external_task("b1", "T-1", title="New feature", task_type="Story")
                r_task = store.sync_external_task("b1", "T-2", title="Checklist", task_type="Task")
                r_bug = store.sync_external_task("b1", "T-3", title="Crash", task_type="Bug")
                self.assertEqual(r_story["work_type"], "feature")
                self.assertEqual(r_task["work_type"], "chore")
                self.assertEqual(r_bug["work_type"], "bug")

                # 2) Shared board classifier skip persists work_type (e.g. research) and non-self_repair project_id
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b-shared", type="memory", project="THP"))
                tracker.seed(
                    Task(board_id="b-shared", key="THP-764", version=1, title="Исследовать ошибки", description="", status="TO DO", task_type="Task")
                )
                prof_self = ProjectProfile(
                    id="autofixer-self",
                    mode="self_repair",
                    tracker=tracker.config,
                    repos={"core": RepoConfig("core", tmp_p)},
                )
                prof_prod = ProjectProfile(
                    id="th-parser",
                    mode="standard",
                    tracker=tracker.config,
                    repos={"web": RepoConfig("web", tmp_p)},
                )
                poller = MultiBoardPoller([tracker])
                catalog = ModelCatalog.load(root / "examples/models.toml")
                skip_dec = TriageDecision(
                    project_id="",
                    work_type="research",
                    complexity="low",
                    confidence=0.95,
                    rationale="Research spike, no code change",
                    needs_confirmation=False,
                    skip=True,
                )
                with (
                    patch("autofixer.cli.check_disk_space", return_value={"ok": True, "checks": []}),
                    patch("autofixer.cli.AuthorExecutor.preflight", return_value=None),
                    patch("autofixer.cli._classify_shared_board_candidate", return_value=skip_dec),
                ):
                    _run_poll_cycle(
                        profiles=[prof_self, prof_prod], poller=poller, store=store, journal=journal,
                        budgets=budgets, state_dir=tmp_p, apply=True, catalog=catalog,
                    )
                it = store.get_internal_task("b-shared", "THP-764")
                assert it is not None
                self.assertEqual(it["stage"], "deferred")
                self.assertEqual(it["work_type"], "research")
                self.assertEqual(it["project_id"], "th-parser")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
