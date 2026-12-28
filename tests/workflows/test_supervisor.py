from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import DeliveryPolicy, FileEdit, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.vcs.patch import apply_edits
from autofixer.vcs.publish import publish_multi_repo
from autofixer.vcs.workspace import git_run, open_multi_repo_workspace
from autofixer.workflows.supervisor import SupervisorEngine


class TestSupervisor(unittest.TestCase):
    def test_recovers_stale_runs_and_notifies_once_for_ready_prs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", root / "repo", edit_paths=("src/**",))},
                )
                # Stale running run (older than 45 min, no live lease)
                old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
                store.upsert_run(
                    run_id="run-stale",
                    project_id="app",
                    board_id="b1",
                    task_key="APP-1",
                    task_version=1,
                    status="running",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'run-stale'", (old_ts,))
                store._conn.commit()

                # Live running run holding a lease -> must NOT be recovered
                store.upsert_run(
                    run_id="run-live",
                    project_id="app",
                    board_id="b1",
                    task_key="APP-2",
                    task_version=1,
                    status="running",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'run-live'", (old_ts,))
                store._conn.commit()

                # Published PR ready for manual merge
                store.upsert_run(
                    run_id="run-pub",
                    project_id="app",
                    board_id="b1",
                    task_key="APP-3",
                    task_version=1,
                    status="published",
                    branch="repair/app-3-v1",
                    pr_urls={"svc": "https://example.org/org/svc/pull/3"},
                    summary="Fixed crash",
                )

                merges: list[tuple[str, str]] = []
                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    notify_merge_fn=lambda rid, msg: merges.append((rid, msg)),
                    is_run_active_fn=lambda r: r.get("task_key") == "APP-2",
                )
                r1 = sup.sweep(apply=True, stale_run_minutes=45)
                self.assertEqual([x["task_key"] for x in r1["stale_runs"]], ["APP-1"])
                self.assertEqual(store.get_run("run-stale")["status"], "failed")
                self.assertEqual(store.get_run("run-live")["status"], "running")
                self.assertEqual(len(merges), 1)
                self.assertEqual(merges[0][0], "run-pub")

                # Second sweep must not duplicate notifications
                r2 = sup.sweep(apply=True, stale_run_minutes=45)
                self.assertEqual(r2["notifications"], [])
                self.assertEqual(len(merges), 1)
            finally:
                store.close()

    def test_detects_merged_prs_and_pr_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "src/b.py").write_text("Y = 1\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")

            tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP", done="DONE"))
            tracker.seed(Task(board_id="b1", key="APP-10", version=1, title="Merged fix", description="", status="CODE REVIEW"))
            tracker.seed(Task(board_id="b1", key="APP-11", version=1, title="Conflicting fix", description="", status="CODE REVIEW"))
            profile = ProjectProfile(
                id="app",
                tracker=tracker.config,
                repos={
                    "svc": RepoConfig(
                        alias="svc",
                        path=repo,
                        base="main",
                        edit_paths=("src/**",),
                        delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/svc", target_branch="main"),
                    )
                },
            )
            with open_multi_repo_workspace(profile, "APP-10", 1) as ws:
                p10 = apply_edits(profile, ws.files_by_repo(), [FileEdit("svc", "src/a.py", "X = 1", "X = 2")])
                pub10 = publish_multi_repo(profile, ws.bases, p10, "APP-10", 1)
            with open_multi_repo_workspace(profile, "APP-11", 1) as ws:
                p11 = apply_edits(profile, ws.files_by_repo(), [FileEdit("svc", "src/b.py", "Y = 1", "Y = 2")])
                pub11 = publish_multi_repo(profile, ws.bases, p11, "APP-11", 1)

            # Merge APP-10 into main, and create conflicting commit on main for APP-11
            git_run(repo, "merge", "--ff-only", pub10.branch)
            (repo / "src/b.py").write_text("Y = 999\n", encoding="utf-8")
            git_run(repo, "add", "src/b.py")
            git_run(repo, "commit", "-m", "upstream conflict on b.py")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                store.upsert_run(
                    run_id="r10", project_id="app", board_id="b1", task_key="APP-10", task_version=1,
                    status="published", branch=pub10.branch, repos=pub10.commits,
                    pr_urls={"svc": "https://github.com/org/svc/pull/10"},
                )
                store.upsert_run(
                    run_id="r11", project_id="app", board_id="b1", task_key="APP-11", task_version=1,
                    status="published", branch=pub11.branch, repos=pub11.commits,
                    pr_urls={"svc": "https://github.com/org/svc/pull/11"},
                )

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                )
                rep = sup.sweep(apply=True)
                self.assertEqual([x["task_key"] for x in rep["merged_prs"]], ["APP-10"])
                self.assertEqual(store.get_run("r10")["status"], "merged")
                self.assertEqual(tracker.get_task("APP-10").status, "DONE")

                self.assertEqual([x["task_key"] for x in rep["pr_conflicts"]], ["APP-11"])
                self.assertEqual(store.get_run("r11")["status"], "pr_conflict")
                self.assertEqual(tracker.get_task("APP-11").status, "TO DO")
                ctrl = store.get_task_queue_control("b1", "APP-11")
                self.assertIsNotNone(ctrl)
                self.assertGreaterEqual(int(ctrl["priority"]), 500)
            finally:
                store.close()

    def test_periodic_auto_sync_deploys_and_dedups_failure_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", root / "repo", edit_paths=("src/**",))},
                )
                alerts: list[str] = []
                state = {"fail": False}

                def _auto_sync():
                    if state["fail"]:
                        return {"ok": False, "status": "failed", "target_sha": "deadbeef1234", "error": "git fetch failed"}
                    return {"ok": True, "status": "deployed", "target_sha": "abc12345"}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    notify_fn=alerts.append,
                    auto_runtime_deploy_hook=_auto_sync,
                )
                r1 = sup.sweep(apply=True)
                self.assertEqual(len(r1["runtime_deploy"]), 1)
                self.assertEqual(alerts, [])

                state["fail"] = True
                r2 = sup.sweep(apply=True)
                self.assertEqual(len(r2["errors"]), 1)
                self.assertEqual(len(alerts), 1)
                # Same SHA failure alert is deduplicated
                sup.sweep(apply=True)
                self.assertEqual(len(alerts), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
