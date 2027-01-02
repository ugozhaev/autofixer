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

    def test_step2a_recovers_missing_prs_with_backoff_and_auto_merges(self):
        from autofixer.core.models import AutonomyPolicy
        from autofixer.vcs.hosting.base import PRStatus
        from uuid import uuid4

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            git_run(repo, "checkout", "-b", "repair/app-10-v1")
            (repo / "src/a.py").write_text("X = 2\n", encoding="utf-8")
            git_run(repo, "add", "src/a.py")
            git_run(repo, "commit", "-m", "fix app-10")
            branch_sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()
            git_run(repo, "checkout", "main")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP", todo="TODO", done="DONE"))
                tracker.seed(Task(board_id="b1", key="APP-10", version=1, title="Fix parser", description="desc", status="TODO"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={
                        "svc": RepoConfig(
                            "svc",
                            repo,
                            base="main",
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/svc", target_branch="main"),
                        )
                    },
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        stage_verify_cmd="true",
                        quiet_auto_merge_notifications=True,
                    ),
                )
                store.upsert_run(
                    run_id="r-10",
                    project_id="app",
                    board_id="b1",
                    task_key="APP-10",
                    task_version=1,
                    status="published",
                    branch="repair/app-10-v1",
                    repos={"svc": branch_sha},
                    pr_urls={},
                    diff_text="--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n",
                    summary="Fixed parser",
                    task_title="Fix parser",
                )
                journal.emit(
                    str(uuid4()),
                    "stage_verify",
                    "confirmed",
                    {"ok": True, "summary": "ok"},
                    project_id="app",
                    run_id="r-10",
                    task_key="APP-10",
                    task_version=1,
                )

                state = {"open_calls": 0, "fail_open": True, "merged_prs": []}

                class _FakeHosting:
                    def open_draft_pr(self, *, repo_cfg, branch, title, body, sibling_prs=None, merge_order=()):
                        state["open_calls"] += 1
                        if state["fail_open"]:
                            raise TimeoutError("<urlopen error timed out>")
                        return "https://bitbucket.org/org/svc/pull-requests/10"

                    def get_pr_status(self, *, repo_cfg, pr_url):
                        return PRStatus(state="OPEN", mergeable=True, merged=False, number=10)

                    def merge_pr(self, *, repo_cfg, pr_url):
                        state["merged_prs"].append(pr_url)
                        return {"state": "MERGED"}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    hosting_factory=lambda _prov: _FakeHosting(),
                )

                # Sweep 1: hosting down -> defers with backoff, does not crash
                rep1 = sup.sweep(apply=True)
                self.assertEqual(state["open_calls"], 1)
                self.assertIsNotNone(store.get_flag("delivery_backoff:pr:r-10"))
                run1 = store.get_run("r-10")
                assert run1 is not None
                self.assertEqual(run1["pr_urls"], {})
                self.assertEqual(run1["status"], "published")
                self.assertEqual(rep1["auto_merges"], [])

                # Sweep 2: backoff still active -> skipped without calling hosting
                sup.sweep(apply=True)
                self.assertEqual(state["open_calls"], 1)

                # Sweep 3: backoff expired + hosting recovered -> backfills PR and auto-merges cleanly
                store.delete_flag("delivery_backoff:pr:r-10")
                state["fail_open"] = False
                rep3 = sup.sweep(apply=True)
                self.assertEqual(state["open_calls"], 2)
                self.assertEqual(state["merged_prs"], ["https://bitbucket.org/org/svc/pull-requests/10"])
                self.assertIsNone(store.get_flag("delivery_backoff:pr:r-10"))
                run3 = store.get_run("r-10")
                assert run3 is not None
                self.assertEqual(run3["pr_urls"], {"svc": "https://bitbucket.org/org/svc/pull-requests/10"})
                self.assertEqual(run3["status"], "merged")
                self.assertEqual(tracker.get_task("APP-10").status, "DONE")
                self.assertEqual(len(rep3["pr_backfills"]), 1)
                self.assertEqual(len(rep3["auto_merges"]), 1)
                self.assertEqual(rep3["auto_merges"][0]["status"], "merged")
            finally:
                store.close()

    def test_step2b_retries_transient_auto_merge_and_respects_policy_gates(self):
        from autofixer.core.models import AutonomyPolicy
        from autofixer.vcs.hosting.base import PRStatus
        from uuid import uuid4

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "src").mkdir()
            (repo / "config").mkdir()
            (repo / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "config/billing.php").write_text("<?php\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")

            def _make_branch(bname: str, rel: str, content: str) -> str:
                git_run(repo, "checkout", "main")
                git_run(repo, "checkout", "-b", bname)
                (repo / rel).write_text(content, encoding="utf-8")
                git_run(repo, "add", rel)
                git_run(repo, "commit", "-m", bname)
                sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()
                git_run(repo, "checkout", "main")
                return sha

            sha_ok = _make_branch("repair/app-767-v1", "src/a.py", "X = 2\n")
            sha_nostage = _make_branch("repair/app-768-v1", "src/a.py", "X = 3\n")
            sha_human = _make_branch("repair/app-769-v1", "config/billing.php", "<?php // edit\n")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP", todo="TODO", done="DONE"))
                tracker.seed(Task(board_id="b1", key="APP-767", version=1, title="Good fix", description="d", status="TODO"))
                tracker.seed(Task(board_id="b1", key="APP-768", version=1, title="No stage", description="d", status="TODO"))
                tracker.seed(Task(board_id="b1", key="APP-769", version=1, title="Billing", description="d", status="TODO"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={
                        "svc": RepoConfig(
                            "svc",
                            repo,
                            base="main",
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/svc", target_branch="main"),
                        )
                    },
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        stage_verify_cmd="true",
                        require_human_merge_paths=("config/billing.php",),
                    ),
                )
                for rid, tk, br, sha, diff_path, pr_n, has_stage in (
                    ("r-767", "APP-767", "repair/app-767-v1", sha_ok, "src/a.py", 4487, True),
                    ("r-768", "APP-768", "repair/app-768-v1", sha_nostage, "src/a.py", 4488, False),
                    ("r-769", "APP-769", "repair/app-769-v1", sha_human, "config/billing.php", 4489, True),
                ):
                    store.upsert_run(
                        run_id=rid,
                        project_id="app",
                        board_id="b1",
                        task_key=tk,
                        task_version=1,
                        status="published",
                        branch=br,
                        repos={"svc": sha},
                        pr_urls={"svc": f"https://bitbucket.org/org/svc/pull-requests/{pr_n}"},
                        diff_text=f"--- a/{diff_path}\n+++ b/{diff_path}\n@@ -1 +1 @@\n-old\n+new\n",
                        summary=f"Summary {tk}",
                        task_title=tk,
                    )
                    if has_stage:
                        journal.emit(
                            str(uuid4()),
                            "stage_verify",
                            "confirmed",
                            {"ok": True, "summary": "ok"},
                            project_id="app",
                            run_id=rid,
                            task_key=tk,
                            task_version=1,
                        )
                    journal.emit(
                        str(uuid4()),
                        "auto_merge",
                        "rejected",
                        {"blockers": ["svc: merge failed (<urlopen error timed out>)"]},
                        project_id="app",
                        run_id=rid,
                        task_key=tk,
                        task_version=1,
                    )

                mstate = {"fail_merge": True, "merged": []}

                class _FakeHosting:
                    def get_pr_status(self, *, repo_cfg, pr_url):
                        num = int(pr_url.rsplit("/", 1)[-1])
                        return PRStatus(state="OPEN", mergeable=True, merged=False, number=num)

                    def merge_pr(self, *, repo_cfg, pr_url):
                        if mstate["fail_merge"]:
                            raise TimeoutError("<urlopen error timed out>")
                        mstate["merged"].append(pr_url)
                        return {"state": "MERGED"}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    hosting_factory=lambda _prov: _FakeHosting(),
                )

                # Sweep 1: transient merge failure sets backoff only on eligible r-767
                rep1 = sup.sweep(apply=True)
                self.assertEqual(len(rep1["auto_merges"]), 1)
                self.assertEqual(rep1["auto_merges"][0]["task_key"], "APP-767")
                self.assertEqual(rep1["auto_merges"][0]["status"], "deferred")
                self.assertIsNotNone(store.get_flag("delivery_backoff:merge:r-767"))

                # Sweep 2: circuit breaker paused -> does NOT merge even if backoff cleared & hosting healthy
                store.delete_flag("delivery_backoff:merge:r-767")
                store.set_flag("auto_merge_paused:app", "paused")
                mstate["fail_merge"] = False
                rep2 = sup.sweep(apply=True)
                self.assertEqual(rep2["auto_merges"], [])
                self.assertEqual(mstate["merged"], [])

                # Sweep 3: circuit breaker resumed -> merges ONLY APP-767
                store.delete_flag("auto_merge_paused:app")
                rep3 = sup.sweep(apply=True)
                self.assertEqual(mstate["merged"], ["https://bitbucket.org/org/svc/pull-requests/4487"])
                self.assertEqual(store.get_run("r-767")["status"], "merged")
                self.assertEqual(store.get_run("r-768")["status"], "published")
                self.assertEqual(store.get_run("r-769")["status"], "published")
                self.assertEqual(tracker.get_task("APP-767").status, "DONE")
                self.assertEqual(len(rep3["auto_merges"]), 1)
                self.assertEqual(rep3["auto_merges"][0]["status"], "merged")
            finally:
                store.close()

    def test_post_merge_check_infra_error_defers_without_tripping_breaker_and_recovers(self):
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
            sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            mode_file = root / "mode.txt"
            mode_file.write_text("outage", encoding="utf-8")
            check_script = root / "check_pm.py"
            check_script.write_text(
                "import json, pathlib, sys\n"
                f"m = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
                "if m == 'outage':\n"
                "    print(json.dumps({'ok': False, 'infra_error': True, 'summary': 'SSH timeout'}))\n"
                "else:\n"
                "    print(json.dumps({'ok': True, 'summary': '0 errors'}))\n",
                encoding="utf-8",
            )
            check_cmd = f"python3 {check_script}"

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        post_merge_check_cmd=check_cmd,
                        post_merge_check_delays_min=(15,),
                        auto_revert_on_post_merge_failure=True,
                    ),
                )
                recent_ts = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
                ancient_ts = (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat().replace("+00:00", "Z")
                store.upsert_run(
                    run_id="r-pm", project_id="app", board_id="b1", task_key="APP-PM", task_version=1,
                    status="merged", branch="repair/app-pm-v1", repos={"svc": sha}, task_title="Recent merge",
                )
                store.upsert_run(
                    run_id="r-old", project_id="app", board_id="b1", task_key="APP-OLD", task_version=1,
                    status="merged", branch="repair/app-old-v1", repos={"svc": sha}, task_title="26h old merge",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-pm'", (recent_ts,))
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-old'", (ancient_ts,))
                store._conn.commit()

                alerts: list[str] = []
                sup = SupervisorEngine(
                    store=store, journal=journal, budgets=budgets,
                    profiles=[profile], trackers_by_board={"b1": tracker}, notify_fn=alerts.append,
                )

                # Sweep 1: prod host unreachable -> r-pm deferred without breaker/revert; r-old skipped_outage (>24h)
                rep1 = sup.sweep(apply=True)
                self.assertIsNone(store.get_flag("auto_merge_paused:app"))
                self.assertIsNone(store.get_flag("supervisor:post_merge:r-pm:15"))
                self.assertIsNotNone(store.get_flag("post_merge_backoff:r-pm:15"))
                self.assertEqual(store.get_flag("supervisor:post_merge:r-old:15"), "skipped_outage")
                self.assertEqual(store.count_post_merge_checks(project_id="app"), {"passed": 0, "failed": 0, "total": 0})
                by_key1 = {x["task_key"]: x for x in rep1["post_merge_checks"]}
                self.assertEqual(by_key1["APP-PM"]["status"], "deferred")
                self.assertEqual(by_key1["APP-OLD"]["status"], "skipped_outage")
                self.assertFalse(any("Ошибка в проде" in a for a in alerts))

                # Sweep 2: backoff active -> r-pm not re-run
                rep2 = sup.sweep(apply=True)
                self.assertEqual(rep2["post_merge_checks"], [])

                # Sweep 3: backoff expired + prod host recovered -> r-pm passes cleanly
                store.delete_flag("post_merge_backoff:r-pm:15")
                mode_file.write_text("ok", encoding="utf-8")
                rep3 = sup.sweep(apply=True)
                self.assertEqual(len(rep3["post_merge_checks"]), 1)
                self.assertTrue(rep3["post_merge_checks"][0]["ok"])
                self.assertEqual(store.get_flag("supervisor:post_merge:r-pm:15"), "ok")
                self.assertIsNone(store.get_flag("post_merge_backoff:r-pm:15"))
                self.assertEqual(store.count_post_merge_checks(project_id="app"), {"passed": 1, "failed": 0, "total": 1})
            finally:
                store.close()

    def test_pending_revert_pr_retries_after_hosting_outage(self):
        from unittest.mock import patch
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
            sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            check_cmd = 'python3 -c \'import json; print(json.dumps({"ok": False, "summary": "PHP Fatal in src/a.py"}))\''
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"svc": RepoConfig("svc", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        post_merge_check_cmd=check_cmd,
                        post_merge_check_delays_min=(15,),
                        auto_revert_on_post_merge_failure=True,
                    ),
                )
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat().replace("+00:00", "Z")
                store.upsert_run(
                    run_id="r-rev", project_id="app", board_id="b1", task_key="APP-REV", task_version=1,
                    status="merged", branch="repair/app-rev-v1", repos={"svc": sha}, task_title="Broken change",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-rev'", (old_ts,))
                store._conn.commit()

                sup = SupervisorEngine(
                    store=store, journal=journal, budgets=budgets,
                    profiles=[profile], trackers_by_board={"b1": tracker},
                )

                with patch(
                    "autofixer.workflows.supervisor.create_revert_pr_chain",
                    return_value={"ok": False, "errors": ["svc: <urlopen error timed out>"], "pr_urls": {}},
                ):
                    sup.sweep(apply=True)
                self.assertIsNotNone(store.get_flag("auto_merge_paused:app"))
                self.assertIsNotNone(store.get_flag("pending_revert:r-rev"))
                self.assertIsNotNone(store.get_flag("delivery_backoff:revert:r-rev"))

                # After backoff expires & hosting recovers -> pending revert succeeds and clears flag
                store.delete_flag("delivery_backoff:revert:r-rev")
                with patch(
                    "autofixer.workflows.supervisor.create_revert_pr_chain",
                    return_value={"ok": True, "errors": [], "pr_urls": {"svc": "https://bitbucket.org/org/svc/pull-requests/999"}},
                ):
                    rep2 = sup.sweep(apply=True)
                self.assertIsNone(store.get_flag("pending_revert:r-rev"))
                self.assertIsNone(store.get_flag("delivery_backoff:revert:r-rev"))
                self.assertEqual(len(rep2["pending_reverts"]), 1)
                self.assertTrue(rep2["pending_reverts"][0]["ok"])
            finally:
                store.close()

    def test_cleanup_preserves_deferred_infra_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_dir = root / "task_ws"
            ws_dir.mkdir()
            (ws_dir / "partial.txt").write_text("saved work", encoding="utf-8")
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(id="app", tracker=tracker.config, repos={"svc": RepoConfig("svc", root / "repo")})
                store.upsert_run(
                    run_id="r-def", project_id="app", board_id="b1", task_key="APP-DEF", task_version=1,
                    status="deferred_infra",
                )
                store.upsert_task_context("app", "APP-DEF", task_dir=str(ws_dir), handoff_summary="partial")
                old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat().replace("+00:00", "Z")
                store._conn.execute("UPDATE task_context SET updated_at = ? WHERE task_key = 'APP-DEF'", (old_ts,))
                store._conn.commit()

                sup = SupervisorEngine(
                    store=store, journal=journal, budgets=budgets,
                    profiles=[profile], trackers_by_board={"b1": tracker},
                )
                res = sup._cleanup_workspaces_and_orphans(datetime.now(timezone.utc), aggressive_disk=True, prune_git_worktrees=False)
                self.assertEqual(res["removed_tasks"], 0)
                self.assertTrue(ws_dir.is_dir())
                self.assertIsNotNone(store.get_task_context("app", "APP-DEF"))
            finally:
                store.close()

    def test_ui_post_merge_soft_hard_auth_expired_and_staging_dedup(self):
        from unittest.mock import patch
        from autofixer.core.models import AutonomyPolicy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "web"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "views").mkdir()
            (repo / "views/form.html").write_text("<div>ok</div>\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            mode_file = root / "ui_mode.txt"
            ui_script = root / "ui_pm.py"
            ui_script.write_text(
                "import json, pathlib, sys\n"
                "p = json.load(sys.stdin)\n"
                f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
                "sdir = pathlib.Path(p.get('screenshots_dir') or '')\n"
                "if mode == 'auth_expired':\n"
                "    print(json.dumps({'ok': False, 'auth_expired': True, 'summary': 'login redirect detected'}))\n"
                "    sys.exit(1)\n"
                "if mode == 'infra_error':\n"
                "    print(json.dumps({'ok': False, 'infra_error': True, 'summary': 'browser timeout'}))\n"
                "    sys.exit(1)\n"
                "if mode == 'fail':\n"
                "    sdir.mkdir(parents=True, exist_ok=True)\n"
                "    (sdir / 'broken.png').write_bytes(b'\\x89PNG\\r\\n\\x1a\\nbad')\n"
                "    print(json.dumps({'ok': False, 'summary': 'TypeError on /tools/vk', 'details': 'cannot read property x', 'screenshots': ['broken.png']}))\n"
                "    sys.exit(1)\n"
                "sdir.mkdir(parents=True, exist_ok=True)\n"
                "(sdir / 'ok.png').write_bytes(b'\\x89PNG\\r\\n\\x1a\\nok')\n"
                "print(json.dumps({'ok': True, 'summary': 'UI healthy', 'screenshots': ['ok.png']}))\n",
                encoding="utf-8",
            )
            ui_cmd = f"python3 {ui_script}"
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="WEB"))
                soft_profile = ProjectProfile(
                    id="web-soft",
                    tracker=tracker.config,
                    repos={"web": RepoConfig("web", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        ui_path_patterns=("views/**",),
                        ui_post_merge_cmd=ui_cmd,
                        ui_post_merge_delay_min=10,
                        ui_post_merge_always=False,
                        ui_post_merge_hard_gate=False,
                        auto_revert_on_post_merge_failure=True,
                    ),
                )
                hard_profile = ProjectProfile(
                    id="web-hard",
                    tracker=tracker.config,
                    repos={"web": RepoConfig("web", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        ui_path_patterns=("views/**",),
                        ui_post_merge_cmd=ui_cmd,
                        ui_post_merge_delay_min=10,
                        ui_post_merge_always=True,
                        ui_post_merge_hard_gate=True,
                        auto_revert_on_post_merge_failure=True,
                    ),
                )
                ts_20m = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
                ts_26h = (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat().replace("+00:00", "Z")
                ui_diff = "--- a/views/form.html\n+++ b/views/form.html\n@@ -1 +1 @@\n-<div>ok</div>\n+<div>new</div>\n"
                be_diff = "--- a/src/calc.py\n+++ b/src/calc.py\n@@ -1 +1 @@\n-1\n+2\n"

                # 1) Non-UI run -> skipped completely
                store.upsert_run(
                    run_id="r-be", project_id="web-soft", board_id="b1", task_key="WEB-BE", task_version=1,
                    status="merged", branch="repair/be", repos={"web": sha}, diff_text=be_diff,
                )
                # 2) UI run already confirmed live by ui_stage_verify -> covered_by_staging when always=False
                store.upsert_run(
                    run_id="r-cov", project_id="web-soft", board_id="b1", task_key="WEB-COV", task_version=1,
                    status="merged", branch="repair/cov", repos={"web": sha}, diff_text=ui_diff,
                )
                from uuid import uuid4

                journal.emit(
                    str(uuid4()), "ui_stage_verify", "confirmed",
                    {"ok": True, "skipped": False, "summary": "staging live ok"},
                    project_id="web-soft", run_id="r-cov", task_key="WEB-COV", task_version=1,
                )
                # 3) UI run (ok)
                store.upsert_run(
                    run_id="r-ok", project_id="web-soft", board_id="b1", task_key="WEB-OK", task_version=1,
                    status="merged", branch="repair/ok", repos={"web": sha}, diff_text=ui_diff,
                )
                for rid in ("r-be", "r-cov", "r-ok"):
                    store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (ts_20m, rid))
                store._conn.commit()

                mode_file.write_text("ok", encoding="utf-8")
                alerts: list[str] = []
                photos: list[tuple[Path, str]] = []
                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[soft_profile, hard_profile],
                    trackers_by_board={"b1": tracker},
                    notify_fn=alerts.append,
                    notify_photo_fn=lambda p, c: photos.append((p, c)),
                    state_dir=root,
                )
                rep1 = sup.sweep(apply=True)
                self.assertEqual(store.get_flag("supervisor:ui_post_merge:r-cov"), "covered_by_staging")
                self.assertIsNone(store.get_flag("supervisor:ui_post_merge:r-be"))
                self.assertEqual(store.get_flag("supervisor:ui_post_merge:r-ok"), "ok")
                self.assertEqual(len(rep1["ui_post_merge_checks"]), 1)
                self.assertEqual(rep1["ui_post_merge_checks"][0]["run_id"], "r-ok")
                self.assertEqual(rep1["ui_post_merge_checks"][0]["screenshots"], ["ok.png"])
                self.assertEqual(store.count_post_merge_checks(project_id="web-soft"), {"passed": 0, "failed": 0, "total": 0})

                # 4) Soft-mode failure -> photo alert + single requeue + NO auto_merge_paused + NO revert PR
                store.upsert_run(
                    run_id="r-soft-fail", project_id="web-soft", board_id="b1", task_key="WEB-SF", task_version=1,
                    status="merged", branch="repair/sf", repos={"web": sha}, diff_text=ui_diff, task_title="Soft UI bug",
                )
                store.set_internal_task_stage("b1", "WEB-SF", "done", project_id="web-soft")
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-soft-fail'", (ts_20m,))
                store._conn.commit()
                mode_file.write_text("fail", encoding="utf-8")
                with patch("autofixer.workflows.supervisor.create_revert_pr_chain") as mock_rev:
                    rep2 = sup.sweep(apply=True)
                    mock_rev.assert_not_called()
                self.assertIsNone(store.get_flag("auto_merge_paused:web-soft"))
                self.assertEqual(store.get_flag("supervisor:ui_post_merge:r-soft-fail"), "fail")
                self.assertEqual(len(photos), 1)
                self.assertEqual(photos[0][0].name, "broken.png")
                self.assertIn("TypeError on /tools/vk", photos[0][1])
                it_sf = store.get_internal_task("b1", "WEB-SF")
                assert it_sf is not None
                self.assertEqual(it_sf["stage"], "ready")
                ctx_sf = store.get_task_context("web-soft", "WEB-SF")
                assert ctx_sf is not None
                self.assertIn("TypeError on /tools/vk", str(ctx_sf.get("handoff_summary") or ""))
                self.assertEqual(rep2["ui_post_merge_checks"][0]["rework_action"], "requeued")

                # 5) Hard-mode failure -> trips auto_merge_paused + calls create_revert_pr_chain
                store.upsert_run(
                    run_id="r-hard-fail", project_id="web-hard", board_id="b1", task_key="WEB-HF", task_version=1,
                    status="merged", branch="repair/hf", repos={"web": sha}, diff_text=ui_diff, task_title="Hard UI bug",
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-hard-fail'", (ts_20m,))
                store._conn.commit()
                with patch(
                    "autofixer.workflows.supervisor.create_revert_pr_chain",
                    return_value={"ok": True, "errors": [], "pr_urls": {"web": "https://example.org/revert/1"}},
                ) as mock_rev_hard:
                    sup.sweep(apply=True)
                    mock_rev_hard.assert_called_once()
                self.assertIsNotNone(store.get_flag("auto_merge_paused:web-hard"))
                self.assertEqual(len(photos), 2)

                # 6) auth_expired (recent -> deferred + deduplicated auth alert, old >24h -> skipped_outage) without breaker
                store.delete_flag("auto_merge_paused:web-soft")
                store.upsert_run(
                    run_id="r-auth", project_id="web-soft", board_id="b1", task_key="WEB-AUTH", task_version=1,
                    status="merged", branch="repair/auth", repos={"web": sha}, diff_text=ui_diff,
                )
                store.upsert_run(
                    run_id="r-auth-old", project_id="web-soft", board_id="b1", task_key="WEB-OLD", task_version=1,
                    status="merged", branch="repair/old", repos={"web": sha}, diff_text=ui_diff,
                )
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-auth'", (ts_20m,))
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-auth-old'", (ts_26h,))
                store._conn.commit()
                mode_file.write_text("auth_expired", encoding="utf-8")
                rep_auth = sup.sweep(apply=True)
                self.assertIsNone(store.get_flag("auto_merge_paused:web-soft"))
                self.assertIsNotNone(store.get_flag("ui_post_merge_backoff:r-auth"))
                self.assertIsNone(store.get_flag("supervisor:ui_post_merge:r-auth"))
                self.assertEqual(store.get_flag("supervisor:ui_post_merge:r-auth-old"), "skipped_outage")
                self.assertIsNotNone(store.get_flag("outage_alert:ui_auth:web-soft"))
                auth_alerts = [a for a in alerts if "UI" in a and ("авторизац" in a.lower() or "сесси" in a.lower())]
                self.assertEqual(len(auth_alerts), 1)
                by_rid = {x["run_id"]: x for x in rep_auth["ui_post_merge_checks"]}
                self.assertEqual(by_rid["r-auth"]["status"], "deferred")
                self.assertTrue(by_rid["r-auth"]["auth_expired"])
                self.assertEqual(by_rid["r-auth-old"]["status"], "skipped_outage")

                # 7) Step 0a1 notifies once when engine sets outage_alert:ui_auth:<pid>
                store.set_flag("outage_alert:ui_auth:web-hard", "staging cookie expired")
                sup.sweep(apply=True)
                self.assertIsNotNone(store.get_flag("supervisor:notified:ui_auth:web-hard"))
            finally:
                store.close()

    def test_cleanup_prunes_expired_ui_artifacts(self):
        import os
        import shutil

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_root = root / "ui-artifacts"
            old_dir = ui_root / "run-old"
            mid_dir = ui_root / "run-mid"
            fresh_dir = ui_root / "run-fresh"
            for d in (old_dir, mid_dir, fresh_dir):
                d.mkdir(parents=True)
                (d / "shot.png").write_bytes(b"png")
            now_dt = datetime.now(timezone.utc)
            old_ts = (now_dt - timedelta(days=20)).timestamp()
            mid_ts = (now_dt - timedelta(days=5)).timestamp()
            os.utime(old_dir, (old_ts, old_ts))
            os.utime(mid_dir, (mid_ts, mid_ts))

            store = StateStore(root / "state.db")
            try:
                sup = SupervisorEngine(
                    store=store,
                    journal=EventJournal(store, component="control"),
                    budgets=BudgetManager(store),
                    profiles=[],
                    trackers_by_board={},
                    state_dir=root,
                )
                r1 = sup._cleanup_workspaces_and_orphans(now_dt, aggressive_disk=False, prune_git_worktrees=False)
                self.assertEqual(r1["removed_ui_artifacts"], 1)
                self.assertFalse(old_dir.exists())
                self.assertTrue(mid_dir.exists())
                self.assertTrue(fresh_dir.exists())

                r2 = sup._cleanup_workspaces_and_orphans(now_dt, aggressive_disk=True, prune_git_worktrees=False)
                self.assertEqual(r2["removed_ui_artifacts"], 1)
                self.assertFalse(mid_dir.exists())
                self.assertTrue(fresh_dir.exists())

                # Symlinked ui-artifacts root must NEVER be traversed or pruned
                ext_target = root / "external_dir"
                ext_child = ext_target / "old-important"
                ext_child.mkdir(parents=True)
                os.utime(ext_child, (old_ts, old_ts))
                shutil.rmtree(ui_root)
                ui_root.symlink_to(ext_target)
                r3 = sup._cleanup_workspaces_and_orphans(now_dt, aggressive_disk=True, prune_git_worktrees=False)
                self.assertEqual(r3["removed_ui_artifacts"], 0)
                self.assertTrue(ext_child.exists())
            finally:
                store.close()

    def test_ui_post_merge_codex_regressions_rework_claim_notify_err_and_dedup_revert(self):
        from unittest.mock import patch
        from autofixer.core.models import AutonomyPolicy
        from autofixer.trackers.poller import MultiBoardPoller

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "web"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "views").mkdir()
            (repo / "views/form.html").write_text("<div>ok</div>\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            seen_payloads = root / "seen.jsonl"
            ui_script = root / "ui_fail.py"
            ui_script.write_text(
                "import json, pathlib, sys\n"
                "p = json.load(sys.stdin)\n"
                f"with pathlib.Path({str(seen_payloads)!r}).open('a', encoding='utf-8') as f: f.write(json.dumps(p) + '\\n')\n"
                "print(json.dumps({'ok': False, 'summary': 'Broken form', 'details': 'ReferenceError'}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="WEB", done="DONE"))
                tracker.seed(Task(board_id="b1", key="WEB-R1", version=1, title="Closed bug", description="", status="DONE"))
                tracker.seed(Task(board_id="b1", key="WEB-R2", version=1, title="Escalated bug", description="", status="DONE"))
                profile = ProjectProfile(
                    id="web",
                    tracker=tracker.config,
                    repos={"web": RepoConfig("web", repo, base="main")},
                    autonomy=AutonomyPolicy(
                        auto_merge="safe",
                        post_merge_check_cmd='python3 -c \'import json; print(json.dumps({"ok": False, "summary": "PHP Fatal"}))\'',
                        post_merge_check_delays_min=(10,),
                        ui_path_patterns=("views/**",),
                        ui_post_merge_cmd=f"python3 {ui_script}",
                        ui_post_merge_delay_min=10,
                        ui_post_merge_always=True,
                        ui_post_merge_hard_gate=True,
                        auto_revert_on_post_merge_failure=True,
                    ),
                )
                ts_20m = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
                ui_diff = "--- a/views/form.html\n+++ b/views/form.html\n@@ -1 +1 @@\n-<div>ok</div>\n+<div>bad</div>\n"
                store.upsert_run(
                    run_id="r-rework", project_id="web", board_id="b1", task_key="WEB-R1", task_version=1,
                    status="merged", branch="repair/r1", repos={"web": sha}, diff_text=ui_diff,
                )
                store.set_internal_task_stage("b1", "WEB-R1", "done", project_id="web", board_status="DONE")
                # Pre-exhaust rework flag for WEB-R2 so it escalates to needs_attention
                store.set_flag("supervisor:ui_post_merge_requeue:web:WEB-R2", "1")
                store.set_flag("supervisor:post_merge:r-esc:10", "ok")
                store.upsert_run(
                    run_id="r-esc", project_id="web", board_id="b1", task_key="WEB-R2", task_version=1,
                    status="merged", branch="repair/r2", repos={"web": sha}, diff_text=ui_diff,
                )
                store.set_internal_task_stage("b1", "WEB-R2", "done", project_id="web", board_status="DONE")
                for rid in ("r-rework", "r-esc"):
                    store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (ts_20m, rid))
                store._conn.commit()

                def _boom_notify(_msg: str) -> None:
                    raise OSError("telegram timeout")

                sup = SupervisorEngine(
                    store=store, journal=journal, budgets=budgets,
                    profiles=[profile], trackers_by_board={"b1": tracker},
                    notify_fn=_boom_notify, state_dir=root,
                    disk_check_fn=lambda: {"ok": True},
                )
                with patch(
                    "autofixer.workflows.supervisor.create_revert_pr_chain",
                    return_value={"ok": True, "errors": [], "pr_urls": {"web": "https://example.org/revert/1"}},
                ) as mock_rev:
                    # Step 3b raises in notify_fn? No, test UI step specifically by marking 3b ok on r-esc and letting 3b+3d both run on r-rework
                    sup.store.set_flag("supervisor:post_merge_alert:r-rework:10", "1")
                    sup.sweep(apply=True)
                    # Even though BOTH Step 3b and Step 3d rejected r-rework, create_revert_pr_chain is called ONCE for r-rework (+ once for r-esc)
                    rev_rids = [call.kwargs["run"]["run_id"] for call in mock_rev.call_args_list]
                    self.assertEqual(rev_rids.count("r-rework"), 1)

                # 1) Notification failure did NOT drop ui_post_merge rejected event; alert flag remains unset
                evs_r1 = [e for e in store.list_events(run_id="r-rework", limit=30) if e["stage"] == "ui_post_merge"]
                self.assertTrue(any(e["state"] == "rejected" for e in evs_r1))
                self.assertEqual(store.get_flag("supervisor:ui_post_merge:r-rework"), "fail")
                self.assertIsNone(store.get_flag("supervisor:ui_post_merge_alert:r-rework"))

                # 2) Payload included unified_diff
                import json as _json
                payloads = [_json.loads(ln) for ln in seen_payloads.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertTrue(all("<div>bad</div>" in p.get("unified_diff", "") for p in payloads))

                # 3) Requeued closed ticket stays ready across sync_external_task and is claimable ONLY with allow_closed_rework=True
                self.assertIsNotNone(store.get_flag("rework_after_merge:b1:WEB-R1"))
                store.sync_external_task("b1", "WEB-R1", board_status="DONE")
                self.assertEqual(store.get_internal_task("b1", "WEB-R1")["stage"], "ready")
                poller = MultiBoardPoller([tracker])
                t_r1 = tracker.get_task("WEB-R1")
                self.assertIsNone(poller.claim_with_lease("b1", t_r1, allow_closed_rework=False))
                self.assertIsNotNone(poller.claim_with_lease("b1", t_r1, allow_closed_rework=True))

                # 4) Escalated needs_attention preserves task_context after cleanup in the same sweep
                self.assertEqual(store.get_internal_task("b1", "WEB-R2")["stage"], "needs_attention")
                ctx_esc = store.get_task_context("web", "WEB-R2")
                self.assertIsNotNone(ctx_esc)
                assert ctx_esc is not None
                self.assertIn("Broken form", str(ctx_esc.get("handoff_summary") or ""))
            finally:
                store.close()

    def test_closes_superseded_prs_from_older_runs_on_merged_and_published_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "web"
            repo.mkdir()
            git_run(repo, "init", "-b", "main")
            (repo / "a.txt").write_text("1\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="WEB", done="DONE"))
                profile = ProjectProfile(
                    id="web",
                    tracker=tracker.config,
                    repos={
                        "web": RepoConfig(
                            "web",
                            repo,
                            base="main",
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
                        )
                    },
                )
                # WEB-S1: old failed PR #10 superseded by newer merged PR #20
                store.upsert_run(
                    run_id="r-s1-old", project_id="web", board_id="b1", task_key="WEB-S1", task_version=1,
                    status="failed", branch="repair/web-s1-v1", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/10"},
                )
                store.upsert_run(
                    run_id="r-s1-new", project_id="web", board_id="b1", task_key="WEB-S1", task_version=1,
                    status="merged", branch="repair/web-s1-v1-r2", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/20"},
                )
                # WEB-S2: old failed PR #30 superseded by newer published PR #31
                store.upsert_run(
                    run_id="r-s2-old", project_id="web", board_id="b1", task_key="WEB-S2", task_version=1,
                    status="failed", branch="repair/web-s2-v1", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/30"},
                )
                store.upsert_run(
                    run_id="r-s2-new", project_id="web", board_id="b1", task_key="WEB-S2", task_version=1,
                    status="published", branch="repair/web-s2-v1-r2", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/31"},
                )
                # WEB-C1: ONLY pr_conflict PR #40 (not superseded) -> MUST NOT be closed
                store.upsert_run(
                    run_id="r-c1", project_id="web", board_id="b1", task_key="WEB-C1", task_version=1,
                    status="pr_conflict", branch="repair/web-c1-v1", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/40"},
                )
                # WEB-RW: merged PR #50 followed by NEWER post-merge rework published PR #51 -> MUST NOT close #51!
                store.upsert_run(
                    run_id="r-rw-1", project_id="web", board_id="b1", task_key="WEB-RW", task_version=1,
                    status="merged", branch="repair/web-rw-v1", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/50"},
                )
                store._conn.execute("UPDATE runs SET updated_at = '2026-12-31T00:00:00Z' WHERE run_id = 'r-rw-1'")
                store._conn.commit()
                store.upsert_run(
                    run_id="r-rw-2", project_id="web", board_id="b1", task_key="WEB-RW", task_version=2,
                    status="published", branch="repair/web-rw-v2", repos={"web": sha},
                    pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/51"},
                )

                closed_urls: list[str] = []

                class _FakeHosting:
                    def close_pr(self, *, repo_cfg, pr_url: str, reason: str = "") -> dict:
                        closed_urls.append(pr_url)
                        return {"provider": "bitbucket", "closed": True, "state": "declined"}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[profile],
                    trackers_by_board={"b1": tracker},
                    hosting_factory=lambda _p: _FakeHosting(),
                    disk_check_fn=lambda: {"ok": True},
                )
                rep1 = sup.sweep(apply=True)
                self.assertEqual(
                    sorted(closed_urls),
                    [
                        "https://bitbucket.org/org/web/pull-requests/10",
                        "https://bitbucket.org/org/web/pull-requests/30",
                    ],
                )
                self.assertEqual(len(rep1["closed_superseded_prs"]), 2)

                # Idempotent on second sweep
                rep2 = sup.sweep(apply=True)
                self.assertEqual(rep2["closed_superseded_prs"], [])
                self.assertEqual(len(closed_urls), 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
