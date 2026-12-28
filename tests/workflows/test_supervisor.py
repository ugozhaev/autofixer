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

                # Dependencies recorded for both APP-1 and APP-2 on mcp_key (plus self-repair blocker)
                deps = store.list_dependencies(status="waiting", project_id="app")
                mcp_deps = [d for d in deps if d["reason"] == "mcp_capability_needed"]
                sr_deps = [d for d in deps if d["reason"] == "self_repair_needed"]
                self.assertEqual({d["blocked_key"] for d in mcp_deps}, {"APP-1", "APP-2"})
                self.assertTrue(all(d["blocker_key"] == mcp_key for d in mcp_deps))
                self.assertEqual({d["blocked_key"] for d in sr_deps}, {"APP-1", "APP-2"})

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
                remaining_mcp = [
                    d for d in store.list_dependencies(status="waiting", project_id="app")
                    if d["reason"] == "mcp_capability_needed"
                ]
                self.assertEqual(remaining_mcp, [])
            finally:
                store.close()

    def test_supervisor_quota_ignores_resolved_and_investigator_diagnoses_out_of_band(self):
        import json
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import FakeProvider
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
        from autofixer.workflows.investigator import IncidentInvestigator

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                tr_app = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", progress="IN PROGRESS")
                tr_self = TrackerConfig(board_id="b-self", type="memory", todo="TO DO", progress="IN PROGRESS")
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
                board_app = InMemoryTracker(tr_app)
                board_self = InMemoryTracker(tr_self)

                # Seed 3 resolved fingerprints -> MUST NOT block max_self_repair_per_day=3
                for idx in range(3):
                    store.upsert_fingerprint(
                        fingerprint=f"supervisor:sr:old-{idx}",
                        project_id="autofixer-self",
                        monitor_name="supervisor",
                        count_delta=1,
                        cooldown_until=0.0,
                        status="resolved",
                        ticket_key="",
                    )

                # Seed 2 recurring engine failures and 1 operational failure (2 occurrences each)
                for n in range(2):
                    journal.emit(str(uuid4()), "review", "rejected", {"error": "all reviewer tiers failed: crash"}, project_id="app", run_id=f"r-bug-{n}", task_key="APP-1", attempt=1)
                    journal.emit(str(uuid4()), "edit", "rejected", {"error": "HTTP 429 quota exceeded"}, project_id="app", run_id=f"r-op-{n}", task_key="APP-2", attempt=1)

                seen_prompts: list[str] = []
                catalog = ModelCatalog(
                    network=NetworkConfig(),
                    tiers={"diag": TierSpec("diag", "fake", "model-diag")},
                )

                def handle(prompt: str, schema: dict):
                    seen_prompts.append(prompt)
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    is_bug = "reviewer" in data["signature"]
                    return {
                        "context": data["context"],
                        "summary": "Падение ревьюера" if is_bug else "Исчерпана квота API",
                        "root_cause": "Нет try/except в engine.py" if is_bug else "Внешний лимит 429",
                        "suspected_file": "autofixer/workflows/engine.py" if is_bug else "",
                        "recommended_action": "Обернуть вызов reviewer.review" if is_bug else "Проверить лимиты провайдера",
                        "is_engine_bug": is_bug,
                    }

                router = ModelRouter(catalog, lambda t: FakeProvider(handle, model=t.model), budgets=budgets)
                # Inject worker log containing a fake bearer token to verify redaction
                investigator = IncidentInvestigator(
                    router,
                    tier_name="diag",
                    log_reader=lambda: "Traceback: Authorization: Bearer sk-secret1234567890abcdef",
                )

                created_tickets: list[tuple[str, str]] = []
                alerts: list[str] = []

                def intake_handler(source, actor, project_id, text, **kw):
                    t = board_self.create_task(title=text.splitlines()[0][:80], description=text, task_type="Bug")
                    created_tickets.append((project_id, text))
                    return {"ticket_key": t.key}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_app, prof_self],
                    trackers_by_board={"b-app": board_app, "b-self": board_self},
                    intake_handler=intake_handler,
                    notify_fn=alerts.append,
                    investigator=investigator,
                )

                res = sup.sweep(apply=True, max_self_repair_per_day=3)
                # Only the engine bug creates a self-repair ticket; operational 429 alerts without ticketing
                self.assertEqual(len(created_tickets), 1)
                self.assertIn("autofixer/workflows/engine.py", created_tickets[0][1])
                self.assertEqual(len(res["diagnoses"]), 2)
                self.assertEqual(len(alerts), 2)
                # Worker log secret must be redacted before reaching LLM
                self.assertTrue(all("sk-secret1234567890abcdef" not in p for p in seen_prompts))

                # Graceful degradation when investigator raises
                class _BrokenInvestigator(IncidentInvestigator):
                    def diagnose(self, **kwargs):
                        raise OSError("diag provider down")

                journal.emit(str(uuid4()), "plan", "rejected", {"error": "boom parser"}, project_id="app", run_id="r-b1", task_key="APP-3", attempt=1)
                journal.emit(str(uuid4()), "plan", "rejected", {"error": "boom parser"}, project_id="app", run_id="r-b2", task_key="APP-3", attempt=2)
                sup.investigator = _BrokenInvestigator(router, tier_name="diag")
                res2 = sup.sweep(apply=True, max_self_repair_per_day=3)
                self.assertEqual(len(created_tickets), 2)
                self.assertTrue(any("investigator:recurring_failure" in e for e in res2["errors"]))
            finally:
                store.close()

    def test_supervisor_detects_pr_conflicts_and_merged_prs(self):
        from autofixer.core.models import DeliveryPolicy, FileEdit
        from autofixer.vcs.patch import apply_edits
        from autofixer.vcs.publish import publish_multi_repo
        from autofixer.vcs.workspace import git_run, open_multi_repo_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "origin.git"
            git_run(root, "init", "--bare", str(remote))
            local = root / "app"
            local.mkdir()
            git_run(local, "init", "-b", "master")
            (local / "src").mkdir()
            (local / "src/a.py").write_text("X = 1\n", encoding="utf-8")
            git_run(local, "add", "-A")
            git_run(local, "commit", "-m", "init")
            git_run(local, "remote", "add", "origin", str(remote))
            git_run(local, "push", "-u", "origin", "master")

            repo_cfg = RepoConfig(
                alias="app",
                path=local,
                base="origin/master",
                read_paths=("src/**",),
                edit_paths=("src/**/*.py",),
                delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/app", target_branch="master"),
            )
            tr_cfg = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", review="CODE REVIEW")
            prof = ProjectProfile(id="app", tracker=tr_cfg, repos={"app": repo_cfg})
            board = InMemoryTracker(tr_cfg)
            t_conflict = board.create_task(title="Conflict task", description="Fix X", task_type="Bug")
            board.transition(t_conflict, "CODE REVIEW", idempotency_key="init-c1")
            t_blocker = board.create_task(title="Blocker task", description="Extend MCP", task_type="Task")
            board.transition(t_blocker, "CODE REVIEW", idempotency_key="init-b1")
            t_parent = board.create_task(title="Parent task", description="Wait for blocker", task_type="Bug")
            board.transition(t_parent, "CODE REVIEW", idempotency_key="init-p1")

            with open_multi_repo_workspace(prof, t_conflict.key, 1) as ws:
                patch1 = apply_edits(prof, ws.files_by_repo(), [FileEdit("app", "src/a.py", "X = 1", "X = 2")])
                pub1 = publish_multi_repo(prof, ws.bases, patch1, t_conflict.key, 1)
            with open_multi_repo_workspace(prof, t_blocker.key, 1) as ws2:
                patch2 = apply_edits(prof, ws2.files_by_repo(), [FileEdit("app", "src/a.py", "X = 1", "X = 3")])
                pub2 = publish_multi_repo(prof, ws2.bases, patch2, t_blocker.key, 1)

            # Merge t_blocker into origin/master (which also conflicts with t_conflict!)
            git_run(local, "push", "origin", f"{pub2.branch}:master")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                store.upsert_run(
                    run_id="run-conflict",
                    project_id="app",
                    board_id="b-app",
                    task_key=t_conflict.key,
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="published",
                    branch=pub1.branch,
                    repos=pub1.commits,
                    pr_urls={"app": "https://bitbucket.org/org/app/pull-requests/10"},
                    diff_text="",
                    summary="Ready",
                )
                store.upsert_run(
                    run_id="run-blocker",
                    project_id="app",
                    board_id="b-app",
                    task_key=t_blocker.key,
                    task_version=1,
                    work_type="task",
                    complexity="low",
                    status="published",
                    branch=pub2.branch,
                    repos=pub2.commits,
                    pr_urls={"app": "https://bitbucket.org/org/app/pull-requests/11"},
                    diff_text="",
                    summary="Ready",
                )
                store.add_dependency(
                    project_id="app",
                    board_id="b-app",
                    blocked_key=t_parent.key,
                    blocker_key=t_blocker.key,
                    reason="mcp_capability_needed",
                )

                alerts: list[str] = []
                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof],
                    trackers_by_board={"b-app": board},
                    notify_fn=alerts.append,
                )
                res = sup.sweep(apply=True)

                # Blocker PR detected as merged -> status updated to merged -> parent task unblocked to TO DO!
                self.assertEqual(len(res["merged_prs"]), 1)
                self.assertEqual(res["merged_prs"][0]["task_key"], t_blocker.key)
                self.assertEqual(store.get_run("run-blocker")["status"], "merged")
                self.assertEqual(board.get_task(t_parent.key).status, "TO DO")

                # Conflicted PR detected -> card moved back to TO DO with file list comment, run marked pr_conflict
                self.assertEqual(len(res["pr_conflicts"]), 1)
                self.assertEqual(res["pr_conflicts"][0]["conflicts"], {"app": ["src/a.py"]})
                self.assertEqual(store.get_run("run-conflict")["status"], "pr_conflict")
                self.assertEqual(board.get_task(t_conflict.key).status, "TO DO")
                self.assertTrue(any("src/a.py" in c for c in board.get_task(t_conflict.key).comments))

                res_repeat = sup.sweep(apply=True)
                self.assertEqual(res_repeat["pr_conflicts"], [])

                # Real OS lease liveness: held lock protects long-running task forever; released lock recovers crashed task in >2 min
                from autofixer.core.lease import LocalLease

                lease_dir = root / "leases"
                holder = LocalLease(lease_dir)
                probe = LocalLease(lease_dir)
                old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
                try:
                    holder.acquire("b-app:ALIVE-1", str(uuid4()))
                    store.upsert_run(run_id="run-alive", project_id="app", board_id="b-app", task_key="ALIVE-1", task_version=1, status="running")
                    store.upsert_run(run_id="run-dead", project_id="app", board_id="b-app", task_key="DEAD-1", task_version=1, status="running")
                    with store._lock:
                        store._conn.execute("UPDATE runs SET updated_at=? WHERE run_id IN ('run-alive', 'run-dead')", (old_ts,))
                        store._conn.commit()
                    sup_live = SupervisorEngine(
                        store=store,
                        journal=journal,
                        budgets=budgets,
                        profiles=[prof],
                        trackers_by_board={"b-app": board},
                        is_run_active_fn=lambda r: probe.is_held(f"{r['board_id']}:{r['task_key']}"),
                    )
                    res_live = sup_live.sweep(apply=True)
                    stale_keys = [s["task_key"] for s in res_live["stale_runs"]]
                    self.assertNotIn("ALIVE-1", stale_keys)
                    self.assertIn("DEAD-1", stale_keys)
                    self.assertEqual(store.get_run("run-alive")["status"], "running")
                    self.assertEqual(store.get_run("run-dead")["status"], "failed")
                finally:
                    holder.close()

                # Duplicate and external open-PR dependency reconciliation:
                # 1) duplicate_of -> moves to CODE REVIEW (not TO DO) with merged PR link
                # 2) covered_by_open_pr (merged) -> moves to CODE REVIEW
                # 3) covered_by_open_pr (declined) -> returns to TO DO
                from autofixer.core.models import DeliveryPolicy
                from autofixer.vcs.hosting.base import PRStatus

                prof_pr = ProjectProfile(
                    id="app",
                    tracker=TrackerConfig(board_id="b-app", type="memory"),
                    repos={
                        "app": RepoConfig(
                            alias="app",
                            path=repo_cfg.path,
                            base="main",
                            edit_paths=("src/**",),
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/app", target_branch="main"),
                        )
                    },
                )
                t_dup = board.create_task(title="Duplicate of blocker", description="Same bug")
                board.transition(t_dup, "APPROVAL", idempotency_key="mv-dup")
                t_ext_merged = board.create_task(title="Covered by merged ext PR", description="Fixed externally")
                board.transition(t_ext_merged, "APPROVAL", idempotency_key="mv-ext-m")
                t_ext_declined = board.create_task(title="Covered by declined ext PR", description="Not merged")
                board.transition(t_ext_declined, "APPROVAL", idempotency_key="mv-ext-d")
                t_ext_parent = board.create_task(title="Blocked by parent branch PR", description="Wrong target")
                board.transition(t_ext_parent, "IN PROGRESS", idempotency_key="mv-ext-p")
                store.upsert_run(
                    run_id="r-ext-parent",
                    project_id="app",
                    board_id="b-app",
                    task_key=t_ext_parent.key,
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="awaiting_approval",
                    summary="Overlaps parent PR",
                )
                store.create_approval(
                    "ap-ext-parent",
                    "r-ext-parent",
                    "app",
                    "open_pr_overlap",
                    {"task_key": t_ext_parent.key, "pr_number": 903},
                )

                store.add_dependency(
                    project_id="app",
                    board_id="b-app",
                    blocked_key=t_dup.key,
                    blocker_key=t_blocker.key,
                    reason="duplicate_of",
                )
                store.add_dependency(
                    project_id="app",
                    board_id="b-app",
                    blocked_key=t_ext_merged.key,
                    blocker_key="pr:app:901|https://bitbucket.org/org/app/pull-requests/901",
                    reason="covered_by_open_pr",
                )
                store.add_dependency(
                    project_id="app",
                    board_id="b-app",
                    blocked_key=t_ext_declined.key,
                    blocker_key="pr:app:902|https://bitbucket.org/org/app/pull-requests/902",
                    reason="covered_by_open_pr",
                )
                store.add_dependency(
                    project_id="app",
                    board_id="b-app",
                    blocked_key=t_ext_parent.key,
                    blocker_key="pr:app:903|https://bitbucket.org/org/app/pull-requests/903",
                    reason="covered_by_open_pr",
                )

                class _ExtHosting:
                    def get_pr_status(self, *, repo_cfg, pr_url):
                        if pr_url.endswith("/901"):
                            return PRStatus(state="merged", mergeable=False, merged=True, number=901, title="Ext fix")
                        if pr_url.endswith("/903"):
                            return PRStatus(
                                state="open",
                                mergeable=True,
                                merged=False,
                                number=903,
                                title="Parent branch to staging",
                                source_branch="main",
                                target_branch="staging",
                            )
                        return PRStatus(state="declined", mergeable=False, merged=False, number=902, title="Abandoned")

                sup_dedup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_pr],
                    trackers_by_board={"b-app": board},
                    hosting_factory=lambda name: _ExtHosting(),
                )
                res_dedup = sup_dedup.sweep(apply=True)
                self.assertEqual(board.get_task(t_dup.key).status, "CODE REVIEW")
                self.assertTrue(any("pull-requests/11" in c for c in board.get_task(t_dup.key).comments))
                self.assertEqual(board.get_task(t_ext_merged.key).status, "CODE REVIEW")
                self.assertTrue(any("pull-requests/901" in c for c in board.get_task(t_ext_merged.key).comments))
                self.assertEqual(board.get_task(t_ext_declined.key).status, "TO DO")
                self.assertTrue(any("pull-requests/902" in c for c in board.get_task(t_ext_declined.key).comments))
                self.assertEqual(board.get_task(t_ext_parent.key).status, "TO DO")
                self.assertEqual(store.get_approval("ap-ext-parent")["status"], "approved")
                self.assertEqual(store.get_run("r-ext-parent")["status"], "approved")
                self.assertEqual(len(res_dedup["unblocked_tasks"]), 4)
            finally:
                store.close()

    def test_supervisor_transitions_merged_pr_to_done_and_never_overrides_newer_already_done(self):
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "repair/m-1-v1"], cwd=repo, check=True, capture_output=True)
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "fix"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "merge", "--no-ff", "repair/m-1-v1", "-m", "merge fix"], cwd=repo, check=True, capture_output=True)

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                cfg = TrackerConfig(board_id="b-m", type="memory", done="DONE")
                prof = ProjectProfile(
                    id="app",
                    repos={"app": RepoConfig(alias="app", path=repo, base="main", edit_paths=("**",))},
                    tracker=cfg,
                )
                board = InMemoryTracker(cfg)
                t1 = Task(board_id="b-m", key="M-1", version=1, title="Merged PR", description="D", status="CODE REVIEW")
                t2 = Task(board_id="b-m", key="M-2", version=1, title="Already done", description="D", status="IN PROGRESS")
                board.seed(t1)
                board.seed(t2)

                # Case 1: latest run is published & branch already merged -> supervisor marks merged + moves ticket to DONE
                store.upsert_run(
                    run_id="r-m1",
                    project_id="app",
                    board_id="b-m",
                    task_key="M-1",
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="published",
                    branch="repair/m-1-v1",
                    pr_urls={"app": "https://example.test/pr/1"},
                )

                # Case 2: older published run + newer already_done run -> supervisor must NOT emit late pr_merged,
                # only reconcile open board card to DONE without touching run status.
                store.upsert_run(
                    run_id="r-m2-old",
                    project_id="app",
                    board_id="b-m",
                    task_key="M-2",
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="published",
                    branch="repair/m-1-v1",
                    pr_urls={"app": "https://example.test/pr/2"},
                )
                time.sleep(0.02)
                store.upsert_run(
                    run_id="r-m2-new",
                    project_id="app",
                    board_id="b-m",
                    task_key="M-2",
                    task_version=2,
                    work_type="bug",
                    complexity="low",
                    status="already_done",
                    summary="Audit verdict=already_done",
                )

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof],
                    trackers_by_board={"b-m": board},
                )
                rep = sup.sweep(apply=True)
                self.assertEqual([x["task_key"] for x in rep["merged_prs"]], ["M-1"])
                self.assertEqual(board.get_task("M-1").status, "DONE")
                self.assertEqual(board.get_task("M-2").status, "DONE")
                self.assertEqual(store.get_run("r-m2-old")["status"], "published")
                self.assertEqual(store.get_run("r-m2-new")["status"], "already_done")
                m2_merge_events = [e for e in store.list_events(project_id="app", limit=20) if e["task_key"] == "M-2" and e["stage"] == "pr_merged"]
                self.assertEqual(m2_merge_events, [])
            finally:
                store.close()

    def test_self_repair_quota_ignores_closed_tickets_and_unblocks_affected_tasks_cross_board(self):
        from autofixer.workflows.investigator import IncidentDiagnosis

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_repo = root / "app"
            sr_repo = root / "sr"
            app_repo.mkdir()
            sr_repo.mkdir()
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)

                tr_app = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", progress="IN PROGRESS", done="DONE")
                tr_sr = TrackerConfig(board_id="b-sr", type="memory", todo="TO DO", progress="IN PROGRESS", done="DONE")
                prof_app = ProjectProfile(
                    id="checker",
                    repos={"app": RepoConfig(alias="app", path=app_repo, edit_paths=("**",))},
                    tracker=tr_app,
                )
                prof_sr = ProjectProfile(
                    id="autofixer-self",
                    mode="self_repair",
                    repos={"core": RepoConfig(alias="core", path=sr_repo, edit_paths=("**",))},
                    tracker=tr_sr,
                )
                board_app = InMemoryTracker(tr_app)
                board_sr = InMemoryTracker(tr_sr)
                t_aff = Task(board_id="b-app", key="CHK-1", version=1, title="Bug", description="D", status="IN PROGRESS")
                board_app.seed(t_aff)

                # Seed 3 already-closed self-repair fingerprints within 24h -> must NOT exhaust quota!
                for idx in (1, 2, 3):
                    tk = f"OLD-{idx}"
                    store.upsert_run(
                        run_id=f"r-old-{idx}",
                        project_id="autofixer-self",
                        board_id="b-sr",
                        task_key=tk,
                        task_version=1,
                        work_type="bug",
                        complexity="low",
                        status="failed",
                    )
                    store.sync_task_board_state("autofixer-self", tk, board_status="closed")
                    store.upsert_fingerprint(
                        fingerprint=f"supervisor:sr:old{idx}",
                        project_id="autofixer-self",
                        monitor_name="supervisor",
                        count_delta=2,
                        cooldown_until=9999999999.0,
                        status="ticketed",
                        ticket_key=tk,
                    )

                # Seed crashed running task on checker board (old updated_at)
                store.upsert_run(
                    run_id="r-chk-1",
                    project_id="checker",
                    board_id="b-app",
                    task_key="CHK-1",
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="running",
                )
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                store._conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = 'r-chk-1'", (old_ts,))
                store._conn.commit()

                class _FakeInv:
                    def diagnose(self, **kwargs):
                        return IncidentDiagnosis(
                            summary="Crash in workspace.py",
                            root_cause="Slash in branch name",
                            suspected_file="autofixer/vcs/workspace.py",
                            recommended_action="Fix resolve_base_ref",
                            is_engine_bug=True,
                            model="test",
                        )

                def fake_intake(source, actor, project_id, text, **kwargs):
                    created = board_sr.create_task(title="Fix resolve_base_ref", description=text)
                    return {"ticket_key": created.key, "project_id": project_id, "ticket_url": ""}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_app, prof_sr],
                    trackers_by_board={"b-app": board_app, "b-sr": board_sr},
                    intake_handler=fake_intake,
                    investigator=_FakeInv(),  # type: ignore[arg-type]
                    is_run_active_fn=lambda _r: False,
                )
                rep1 = sup.sweep(apply=True, max_self_repair_per_day=3)
                self.assertEqual(len(rep1["self_repair_tickets"]), 1)
                sr_key = rep1["self_repair_tickets"][0]["ticket_key"]
                deps = store.list_dependencies(status="waiting")
                self.assertEqual(len(deps), 1)
                self.assertEqual(deps[0]["blocked_key"], "CHK-1")
                self.assertEqual(deps[0]["blocker_key"], f"self_repair:autofixer-self:{sr_key}")

                # Before self-repair ticket is DONE, CHK-1 stays IN PROGRESS
                rep2 = sup.sweep(apply=True)
                self.assertEqual(rep2["unblocked_tasks"], [])
                self.assertEqual(board_app.get_task("CHK-1").status, "IN PROGRESS")

                # Once self-repair ticket moves to DONE on board_sr, CHK-1 on board_app auto-returns to TO DO
                board_sr.transition(board_sr.get_task(sr_key), "DONE", idempotency_key="sr-done-1")
                rep3 = sup.sweep(apply=True)
                self.assertEqual(len(rep3["unblocked_tasks"]), 1)
                self.assertEqual(board_app.get_task("CHK-1").status, "TO DO")
                self.assertEqual(store.list_dependencies(status="waiting"), [])
                self.assertTrue(any(sr_key in c for c in board_app.comments_for("CHK-1")))
            finally:
                store.close()

    def test_supervisor_gates_self_repair_unblock_on_runtime_deploy_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                prof_app = ProjectProfile(
                    id="app-proj",
                    tracker=TrackerConfig(board_id="b-app", type="memory"),
                    repos={"app": RepoConfig("app", root / "app", edit_paths=("src/**",))},
                )
                prof_sr = ProjectProfile(
                    id="autofixer-self",
                    mode="self_repair",
                    tracker=TrackerConfig(board_id="b-sr", type="memory"),
                    repos={"core": RepoConfig("core", root / "sr", edit_paths=("autofixer/**",))},
                )
                board_app = InMemoryTracker(prof_app.tracker)
                board_app.seed(
                    Task(board_id="b-app", key="APP-1", version=1, title="App bug", description="Err", status="IN PROGRESS")
                )
                board_sr = InMemoryTracker(prof_sr.tracker)
                board_sr.seed(
                    Task(board_id="b-sr", key="SR-9", version=2, title="Fix engine", description="Fix", status="DONE")
                )
                store.add_dependency(
                    project_id="app-proj",
                    board_id="b-app",
                    blocked_key="APP-1",
                    blocker_key="self_repair:autofixer-self:SR-9",
                    reason="self_repair_needed",
                )
                alerts: list[str] = []
                deploy_calls: list[tuple[str, str]] = []
                should_succeed = [False]

                def _deploy_hook(sr_pid: str, sr_key: str) -> dict:
                    deploy_calls.append((sr_pid, sr_key))
                    if should_succeed[0]:
                        return {"ok": True, "deployed": True, "status": "deployed"}
                    return {"ok": False, "deployed": False, "status": "rolled_back", "error": "smoke check failed"}

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_app, prof_sr],
                    trackers_by_board={"b-app": board_app, "b-sr": board_sr},
                    notify_fn=alerts.append,
                    runtime_deploy_hook=_deploy_hook,
                )

                # 1) Deploy fails -> dependent APP-1 stays blocked and operator is alerted
                rep_fail = sup.sweep(apply=True)
                self.assertEqual(deploy_calls, [("autofixer-self", "SR-9")])
                self.assertEqual(rep_fail["unblocked_tasks"], [])
                self.assertEqual(board_app.get_task("APP-1").status, "IN PROGRESS")
                self.assertEqual(len(store.list_dependencies(status="waiting")), 1)
                self.assertTrue(any("SR-9" in a and "runtime" in a for a in alerts))

                # 2) Next sweep deploy succeeds -> APP-1 is unblocked and returned to TO DO
                should_succeed[0] = True
                rep_ok = sup.sweep(apply=True)
                self.assertEqual(len(deploy_calls), 2)
                self.assertEqual(len(rep_ok["unblocked_tasks"]), 1)
                self.assertEqual(board_app.get_task("APP-1").status, "TO DO")
                self.assertEqual(store.list_dependencies(status="waiting"), [])
            finally:
                store.close()

    def test_supervisor_periodic_auto_sync_deploys_and_dedups_failure_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                alerts: list[str] = []
                calls: list[int] = []
                next_result: list[dict] = [{"ok": True, "status": "up_to_date", "synced_files": []}]

                def _auto_hook() -> dict:
                    calls.append(1)
                    return dict(next_result[0])

                sup = SupervisorEngine(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[],
                    trackers_by_board={},
                    notify_fn=alerts.append,
                    auto_runtime_deploy_hook=_auto_hook,
                )

                # Dry sweep (apply=False) does not invoke auto-sync
                sup.sweep(apply=False)
                self.assertEqual(calls, [])

                # Up-to-date live sweep runs hook once and stays quiet in report
                rep_up = sup.sweep(apply=True)
                self.assertEqual(len(calls), 1)
                self.assertEqual(rep_up["runtime_deploy"], [])

                # Deployed live sweep records deploy entry in report
                next_result[0] = {"ok": True, "status": "deployed", "target_sha": "abc123456789", "synced_files": ["/ext/main.js"]}
                rep_dep = sup.sweep(apply=True)
                self.assertEqual(len(rep_dep["runtime_deploy"]), 1)
                self.assertEqual(rep_dep["runtime_deploy"][0]["task_key"], "auto_sync")
                self.assertEqual(rep_dep["runtime_deploy"][0]["status"], "deployed")

                # Failure alerts once per target_sha without crashing sweep
                next_result[0] = {"ok": False, "status": "failed", "target_sha": "deadbeef1234", "error": "merge failed"}
                rep_f1 = sup.sweep(apply=True)
                rep_f2 = sup.sweep(apply=True)
                self.assertEqual(len(rep_f1["errors"]), 1)
                self.assertEqual(len(rep_f2["errors"]), 1)
                self.assertEqual(len(alerts), 1)
                self.assertIn("Автообновление runtime", alerts[0])
            finally:
                store.close()

    def test_supervisor_does_not_cascade_new_mcp_gap_onto_failed_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                prof = ProjectProfile(
                    id="app",
                    repos={"svc": RepoConfig(alias="svc", path=root, edit_paths=("src/**",))},
                    tracker=TrackerConfig(board_id="b-app", type="memory"),
                    autonomy=AutonomyPolicy(auto_mcp_readonly=True),
                )
                # Existing failed blocker APP-OLD already blocks APP-1
                store.upsert_run(run_id="r-old", project_id="app", board_id="b-app", task_key="APP-OLD", task_version=1, status="failed")
                store.add_dependency(project_id="app", board_id="b-app", blocked_key="APP-1", blocker_key="APP-OLD", reason="mcp_capability_needed")
                store.upsert_run(run_id="r-new", project_id="app", board_id="b-app", task_key="APP-2", task_version=1, status="awaiting_approval")
                store.create_approval("ap-new", "r-new", "app", "mcp_capability_needed", {"task_key": "APP-2", "missing_mcp_capabilities": ["read_other_metric"]})

                created_tickets: list[str] = []

                def fake_intake(source: str, actor: str, project_id: str, text: str, **kwargs):
                    tk = f"APP-NEW-{len(created_tickets) + 1}"
                    created_tickets.append(tk)
                    return {"ticket_key": tk}

                sup = SupervisorEngine(
                    profiles=[prof],
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    trackers_by_board={},
                    intake_handler=fake_intake,
                )
                rep = sup.sweep(apply=True)
                self.assertEqual(len(created_tickets), 1)
                self.assertEqual(rep["mcp_followups"][0]["reused_blocker"], "")
                self.assertEqual(rep["mcp_followups"][0]["ticket_key"], "APP-NEW-1")
            finally:
                store.close()

    def test_supervisor_auto_clears_intermediate_triage_approval_and_returns_to_todo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tr_cfg = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", approval="APPROVAL")
                tracker = InMemoryTracker(tr_cfg)
                tracker.seed(
                    Task(
                        board_id="b-app",
                        key="APP-807",
                        version=3,
                        title="Filter bug",
                        description="Desc",
                        status="APPROVAL",
                    )
                )
                prof = ProjectProfile(
                    id="app",
                    repos={"svc": RepoConfig(alias="svc", path=root, edit_paths=("src/**",))},
                    tracker=tr_cfg,
                    autonomy=AutonomyPolicy(skip_intermediate_approvals=True),
                )
                store.create_approval(
                    "triage-b-app-APP-807",
                    "triage-b-app-APP-807",
                    "app",
                    "triage_confirm",
                    {"task_key": "APP-807", "decision": "app", "work_type": "bug", "confidence": 0.7},
                )
                sup = SupervisorEngine(
                    profiles=[prof],
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    trackers_by_board={"b-app": tracker},
                )
                rep = sup.sweep(apply=True)
                self.assertEqual(store.get_approval("triage-b-app-APP-807")["status"], "approved")
                self.assertEqual(tracker.get_task("APP-807").status, "TO DO")
                self.assertTrue(any(u.get("task_key") == "APP-807" and u.get("moved_to") == "TO DO" for u in rep["unblocked_tasks"]))
            finally:
                store.close()

    def test_supervisor_auto_revives_failed_blocker_releases_rejected_blocker_and_tracks_poll_flags(self):
        from autofixer.control.service import canonical_task_status
        from autofixer.messengers.channels import ChannelMatcher, ChatChannelRule

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="control")
                budgets = BudgetManager(store)
                tr_cfg = TrackerConfig(board_id="b-app", type="memory", todo="TO DO", rework="REWORK")
                tracker = InMemoryTracker(tr_cfg)
                tracker.seed(Task(board_id="b-app", key="APP-804", version=1, title="MCP gap", description="D", status="REWORK"))
                tracker.seed(Task(board_id="b-app", key="APP-765", version=1, title="Waiting", description="D", status="APPROVAL"))
                tracker.seed(Task(board_id="b-app", key="APP-802", version=1, title="Rejected blocker", description="D", status="REWORK"))
                tracker.seed(Task(board_id="b-app", key="APP-781", version=1, title="Blocked by rejected", description="D", status="APPROVAL"))
                prof = ProjectProfile(
                    id="app",
                    repos={"svc": RepoConfig(alias="svc", path=root, edit_paths=("src/**",))},
                    tracker=tr_cfg,
                )
                store.upsert_run(run_id="r-804", project_id="app", board_id="b-app", task_key="APP-804", task_version=1, status="failed")
                store.upsert_run(run_id="r-802", project_id="app", board_id="b-app", task_key="APP-802", task_version=1, status="rejected")
                store.add_dependency(project_id="app", board_id="b-app", blocked_key="APP-765", blocker_key="APP-804", reason="mcp_capability_needed")
                store.add_dependency(project_id="app", board_id="b-app", blocked_key="APP-781", blocker_key="APP-802", reason="mcp_capability_needed")

                sup = SupervisorEngine(
                    profiles=[prof],
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    trackers_by_board={"b-app": tracker},
                )
                sup.sweep(apply=True)
                # Failed blocker APP-804 is revived back to TO DO
                self.assertEqual(tracker.get_task("APP-804").status, "TO DO")
                # Blocked task APP-781 behind rejected blocker APP-802 is released to TO DO
                self.assertEqual(tracker.get_task("APP-781").status, "TO DO")
                self.assertFalse(any(d["blocked_key"] == "APP-781" for d in store.list_dependencies(status="waiting")))

                # record_board_poll uses runtime_flags without writing to events table
                before_ev = len(store.list_events(limit=50))
                store.record_board_poll("app", board_id="b-app", pending=2, keys=["APP-804", "APP-781"])
                self.assertEqual(len(store.list_events(limit=50)), before_ev)
                self.assertEqual(store.get_latest_board_polls()["app"]["pending"], 2)

                # 5 canonical task statuses
                self.assertEqual(canonical_task_status("queued"), "queued")
                self.assertEqual(canonical_task_status("pr_conflict"), "running")
                self.assertEqual(canonical_task_status("published"), "review")
                self.assertEqual(canonical_task_status("merged"), "done")
                self.assertEqual(canonical_task_status("budget_exhausted"), "failed")

                # Short conversational noise filter drops acknowledgments & brief replies
                matcher = ChannelMatcher([ChatChannelRule(id="c1", chat_id="-1001", project_id="app", filter_mode="keywords", include_patterns=(".*",), min_length=2)])
                self.assertFalse(matcher.match_chat("-1001", "проверьте").matched)
                self.assertFalse(matcher.match_chat("-1001", "да, там так и было", context={"reply_to_text": "parent"}).matched)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
