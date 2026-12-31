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
                    repos={"svc": RepoConfig("svc", root / "repo")},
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

                # Published PR ready for manual merge (description fetched lazily from tracker when absent in DB)
                tracker.seed(
                    Task(
                        board_id="b1",
                        key="APP-3",
                        version=1,
                        title="Фильтр профилей падает на пустой дате",
                        description="<p>Пользователь выбирает фильтр по возрасту &gt; 18 и получает 500 при пустом поле даты рождения.</p>",
                        status="TO DO",
                    )
                )
                store.upsert_run(
                    run_id="run-pub",
                    project_id="app",
                    board_id="b1",
                    task_key="APP-3",
                    task_version=1,
                    work_type="bug",
                    task_title="Фильтр профилей падает на пустой дате",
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
                self.assertIn("· Баг", merges[0][1])
                self.assertIn("Задача: Фильтр профилей падает на пустой дате", merges[0][1])
                self.assertIn("Описание: Пользователь выбирает фильтр по возрасту > 18", merges[0][1])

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
                self.assertEqual(store.get_internal_task("b1", "APP-11")["stage"], "ready")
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
                    repos={"svc": RepoConfig("svc", root / "repo")},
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

    def test_crash_recovery_requeues_bounded_recovers_live_sessions_and_cleans_containers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(
                    TrackerConfig(board_id="b1", type="memory", project="APP", todo="TO DO", progress="IN PROGRESS", rework="REWORK", done="DONE")
                )
                tracker.seed(Task(board_id="b1", key="APP-50", version=1, title="Crashed bug", description="", status="IN PROGRESS"))
                tracker.seed(Task(board_id="b1", key="APP-51", version=1, title="Manually done", description="", status="DONE"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", root / "repo")},
                )
                ws_dir = root / "tasks" / "app__APP-50" / "workspace"
                ws_dir.mkdir(parents=True)
                (ws_dir / "partial.py").write_text("# saved\n", encoding="utf-8")

                old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
                alerts: list[str] = []
                cleaned_containers: list[str] = []

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    notify_fn=alerts.append,
                    is_run_active_fn=lambda r: False,
                    cleanup_containers_fn=lambda rid: (cleaned_containers.append(rid) or [f"cid-{rid}"]),
                    max_crash_requeues=2,
                )

                # Crash 1 & Crash 2 -> auto-requeue to TO DO, live_session -> failed, workspace preserved
                for idx in (1, 2):
                    rid = f"run-crash-{idx}"
                    tracker._tasks["APP-50"] = Task(board_id="b1", key="APP-50", version=1, title="Crashed bug", description="", status="IN PROGRESS")
                    store.upsert_run(run_id=rid, project_id="app", board_id="b1", task_key="APP-50", task_version=1, status="in_progress")
                    store.upsert_live_session(
                        run_id=rid, project_id="app", board_id="b1", task_key="APP-50", task_version=1,
                        status="running", session_dir=str(ws_dir.parent),
                    )
                    store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (old_ts, rid))
                    store._conn.execute("UPDATE live_sessions SET updated_at = ? WHERE run_id = ?", (old_ts, rid))
                    store._conn.commit()

                    rep = sup.sweep(apply=True, stale_run_minutes=45)
                    self.assertEqual(store.get_run(rid)["status"], "failed")
                    self.assertEqual(store.get_live_session(rid)["status"], "failed")
                    self.assertFalse(store.has_active_live_session("app", "APP-50"))
                    self.assertEqual(store.get_internal_task("b1", "APP-50")["stage"], "ready")
                    self.assertTrue((ws_dir / "partial.py").is_file())
                    self.assertIn(rid, cleaned_containers)
                    self.assertEqual(rep["stale_runs"][0]["board_action"], "requeued")
                    self.assertEqual(alerts, [])

                # Crash 3 (exceeds max_crash_requeues=2) -> escalate internally to needs_attention + deduplicated alert
                tracker._tasks["APP-50"] = Task(board_id="b1", key="APP-50", version=1, title="Crashed bug", description="", status="IN PROGRESS")
                store.upsert_run(run_id="run-crash-3", project_id="app", board_id="b1", task_key="APP-50", task_version=1, status="in_progress")
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'run-crash-3'", (old_ts,))
                store._conn.commit()
                rep3 = sup.sweep(apply=True, stale_run_minutes=45)
                self.assertEqual(rep3["stale_runs"][0]["board_action"], "escalated")
                self.assertEqual(store.get_internal_task("b1", "APP-50")["stage"], "needs_attention")
                self.assertEqual(len(alerts), 1)

                # Manually moved DONE card must NOT be requeued and syncs internal stage to done
                store.upsert_run(run_id="run-done-51", project_id="app", board_id="b1", task_key="APP-51", task_version=1, status="in_progress")
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'run-done-51'", (old_ts,))
                store._conn.commit()
                sup.sweep(apply=True, stale_run_minutes=45)
                self.assertEqual(tracker.get_task("APP-51").status, "DONE")
                self.assertEqual(store.get_internal_task("b1", "APP-51")["stage"], "done")

                # Independent orphaned live_sessions: stale chatting -> paused; paused & resume_requested untouched
                for rid, st in (("s-chat", "chatting"), ("s-paused", "paused"), ("s-res", "resume_requested")):
                    store.upsert_live_session(
                        run_id=rid, project_id="app", board_id="b1", task_key=f"APP-{rid}", task_version=1, status=st,
                    )
                    store._conn.execute("UPDATE live_sessions SET updated_at = ? WHERE run_id = ?", (old_ts, rid))
                store._conn.commit()

                sup.sweep(apply=True, stale_run_minutes=45)
                self.assertEqual(store.get_live_session("s-chat")["status"], "paused")
                self.assertEqual(store.get_live_session("s-paused")["status"], "paused")
                self.assertEqual(store.get_live_session("s-res")["status"], "resume_requested")
            finally:
                store.close()

    def test_low_disk_cleanup_orphan_tmp_pruning_and_publication_recovery(self):
        import os
        import sqlite3
        from unittest.mock import patch

        from autofixer.core.lease import LocalLease
        from autofixer.core.receipts import ReceiptStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            repo = root / "app"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")

            # Create an expired orphan temp dir and a fresh temp dir
            old_tmp = tmp_dir / "autofixer-orphan-old"
            old_tmp.mkdir()
            old_mtime = (datetime.now(timezone.utc) - timedelta(hours=4)).timestamp()
            os.utime(old_tmp, (old_mtime, old_mtime))
            fresh_tmp = tmp_dir / "autofixer-fresh"
            fresh_tmp.mkdir()

            store = StateStore(state_dir / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", repo, base="main")},
                )

                # Seed an interrupted two-phase publication receipt
                rs = ReceiptStore(state_dir / "receipts" / "app.json")
                with open_multi_repo_workspace(profile, "APP-70", 1) as ws:
                    p70 = apply_edits(profile, ws.files_by_repo(), [FileEdit("svc", "src/a.py", "X = 1", "X = 7")])
                    with self.assertRaises(RuntimeError):
                        publish_multi_repo(profile, ws.bases, p70, "APP-70", 1, receipt_store=rs, fail_after_repo="svc")

                alerts: list[str] = []
                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    notify_fn=alerts.append,
                    state_dir=state_dir,
                    lease_factory=lambda: LocalLease(state_dir / "leases"),
                    temp_dir=tmp_dir,
                    disk_check_fn=lambda: {"ok": False, "checks": [], "detail": "state LOW (100 MB < 1024 MB)"},
                )

                rep = sup.sweep(apply=True)
                self.assertEqual(len(rep["publication_recoveries"]), 1)
                self.assertEqual(rep["publication_recoveries"][0]["status"], "recovered")
                self.assertEqual(rs.read()["status"], "published")
                self.assertFalse(old_tmp.exists())
                self.assertTrue(fresh_tmp.exists())
                self.assertEqual(len(alerts), 1)
                self.assertIn("Мало места", alerts[0])

                # Even if SQLite fails with OperationalError on disk full, alert still fires without crashing
                with patch.object(store, "get_flag", side_effect=sqlite3.OperationalError("database or disk is full")):
                    sup.sweep(apply=True)
                self.assertEqual(len(alerts), 2)
            finally:
                store.close()

    def test_post_merge_check_pass_and_regression_trips_circuit_breaker_and_alerts(self):
        from autofixer.core.models import AutonomyPolicy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            (repo / "src/a.py").write_text("X = 2\n", encoding="utf-8")
            git_run(repo, "add", "src/a.py")
            git_run(repo, "commit", "-m", "bad merged change")
            bad_sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                # Command returns ok=True for APP-OK and ok=False for APP-BAD
                check_cmd = (
                    'python3 -c \'import json,sys; d=json.load(sys.stdin); '
                    'ok = (d["task_key"] == "APP-OK"); '
                    'print(json.dumps({"ok": ok, "summary": "0 errors" if ok else "PHP Fatal in src/a.py"}))\''
                )
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        post_merge_check_cmd=check_cmd,
                        post_merge_check_delays_min=(15,),
                        auto_revert_on_post_merge_failure=True,
                        quiet_auto_merge_notifications=True,
                    ),
                )
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat().replace("+00:00", "Z")
                store.upsert_run(
                    run_id="r-ok", project_id="app", board_id="b1", task_key="APP-OK", task_version=1,
                    status="merged", branch="repair/app-ok-v1", repos={"svc": bad_sha},
                    task_title="Clean fix",
                )
                store.upsert_run(
                    run_id="r-bad", project_id="app", board_id="b1", task_key="APP-BAD", task_version=1,
                    status="merged", branch="repair/app-bad-v1", repos={"svc": bad_sha},
                    task_title="Broken fix",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id IN ('r-ok', 'r-bad')", (old_ts,))
                store._conn.commit()

                alerts: list[str] = []
                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    notify_fn=alerts.append,
                )
                rep = sup.sweep(apply=True)
                self.assertEqual(len(rep["post_merge_checks"]), 2)
                by_key = {x["task_key"]: x for x in rep["post_merge_checks"]}
                self.assertTrue(by_key["APP-OK"]["ok"])
                self.assertFalse(by_key["APP-BAD"]["ok"])
                self.assertTrue(by_key["APP-BAD"]["revert"]["ok"])

                # Circuit breaker tripped, task requeued once with prod feedback in handoff, and alert fired ONLY for regression
                self.assertIsNotNone(store.get_flag("auto_merge_paused:app"))
                self.assertEqual(by_key["APP-BAD"]["rework_action"], "requeued")
                it_bad = store.get_internal_task("b1", "APP-BAD")
                assert it_bad is not None
                self.assertEqual(it_bad["stage"], "ready")
                tctx_bad = store.get_task_context("app", "APP-BAD")
                assert tctx_bad is not None
                self.assertIn("PHP Fatal in src/a.py", tctx_bad["handoff_summary"])
                self.assertEqual(len(alerts), 1)
                self.assertIn("Ошибка в проде", alerts[0])
                self.assertIn("PHP Fatal", alerts[0])
                self.assertIn("возвращена в очередь на доработку", alerts[0])
                self.assertEqual(store.count_post_merge_checks(project_id="app"), {"passed": 1, "failed": 1, "total": 2})

                # Second sweep deduplicates already-checked windows
                rep2 = sup.sweep(apply=True)
                self.assertEqual(rep2["post_merge_checks"], [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
