import json
from pathlib import Path
import tempfile
import unittest

from autofixer.cli import _apply_outcome_to_board
from autofixer.core.budgets import BudgetManager
from autofixer.core.models import (
    AutonomyPolicy,
    BacklogPolicy,
    ModelPolicy,
    ProjectProfile,
    RepoConfig,
    Task,
    TrackerConfig,
    VerificationResult,
)
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.vcs.git_audit import collect_git_evidence
from autofixer.vcs.workspace import git_run, open_multi_repo_workspace
from autofixer.workflows.auditor import TicketAuditor, compute_effective_complexity
from autofixer.workflows.engine import WorkflowEngine, WorkflowOutcome


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", "main")
    for rel, body in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")


def _catalog() -> ModelCatalog:
    return ModelCatalog(
        tiers={
            "fast-default": TierSpec(name="fast-default", provider="codex", model="m-fast"),
            "balanced-default": TierSpec(name="balanced-default", provider="codex", model="m-med"),
            "strong-default": TierSpec(name="strong-default", provider="claude", model="m-high"),
            "strong-reviewer": TierSpec(name="strong-reviewer", provider="claude", model="m-rev"),
        },
        network=NetworkConfig(mode="direct"),
    )


class _NonReproRunner:
    def verify(self, profile, bases, patch) -> VerificationResult:
        return VerificationResult(
            passed=False,
            repro_failed_before=False,
            repro_passed_after=True,
            regression_passed=True,
            summary="repro already passed on base HEAD",
        )


class TestAuditAndSizing(unittest.TestCase):
    def test_git_audit_detects_commits_and_dev_branches_with_zero_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "app"
            _init_repo(repo, {"src/app.py": "def run():\n    return 1\n"})
            # Add commit mentioning DEMO-9 and a developer branch + an autofixer branch
            (repo / "src/app.py").write_text("def run():\n    return 2\n", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "fix DEMO-9 return value")
            git_run(repo, "branch", "feature/DEMO-9-wip")
            git_run(repo, "branch", "repair/DEMO-9-v1")

            profile = ProjectProfile(
                id="demo",
                repos={"app": RepoConfig(alias="app", path=repo, edit_paths=("src/**",))},
                tracker=TrackerConfig(board_id="b1", type="memory"),
            )
            task = Task(
                board_id="b1",
                key="DEMO-9",
                version=1,
                title="Fix run()",
                description="Should return 2",
                status="TO DO",
                created_at="2020-01-01T00:00:00Z",
            )
            with open_multi_repo_workspace(profile, task.key, task.version) as ws:
                ev = collect_git_evidence(profile, task, ws.bases)
                self.assertTrue(ev.has_post_creation_commits)
                self.assertEqual(ev.active_dev_branches, ("app:feature/DEMO-9-wip",))
                self.assertEqual(ev.autofixer_branches, ("app:repair/DEMO-9-v1",))
                self.assertTrue(any("DEMO-9" in c["subject"] for c in ev.key_commits))

                # Future created_at yields zero post-creation commits
                future_task = Task(
                    board_id="b1",
                    key="DEMO-999",
                    version=1,
                    title="Future",
                    description="D",
                    status="TO DO",
                    created_at="2099-01-01T00:00:00Z",
                )
                ev_none = collect_git_evidence(profile, future_task, ws.bases)
                self.assertFalse(ev_none.has_post_creation_commits)
                self.assertEqual(ev_none.active_dev_branches, ())

    def test_auditor_verdicts_already_done_low_confidence_dev_branch_and_epic_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(repo, {"src/app.py": "def run():\n    return 2\n"})
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                profile = ProjectProfile(
                    id="demo",
                    repos={"app": RepoConfig(alias="app", path=repo, edit_paths=("src/**",))},
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    autonomy=AutonomyPolicy(skip_intermediate_approvals=False),
                    backlog=BacklogPolicy(audit_required=True, skip_task_types=("Epic",)),
                )

                # 1) High-confidence already_done stops workflow without editing
                def fake_done(prompt, _schema):
                    body = json.loads(prompt.split("\nDATA\n", 1)[1])
                    return {
                        "context": body["context"],
                        "status": "already_done",
                        "confidence": 0.92,
                        "rationale": "run() already returns 2",
                        "evidence_commits": ["abc1234"],
                        "evidence_paths": ["app/src/app.py"],
                        "remaining_scope": "",
                        "recommended_complexity": "low",
                    }

                provider = FakeProvider(fake_done)
                router = ModelRouter(_catalog(), lambda _t: provider, budgets=budgets)
                auditor = TicketAuditor(router)
                engine = WorkflowEngine(
                    router=router,
                    runner=_NonReproRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    auditor=auditor,
                )
                task = Task(board_id="b1", key="DEMO-1", version=1, title="Return 2", description="Fix", status="TO DO")
                out = engine.execute(profile, task, is_backlog=True)
                self.assertEqual(out.status, "already_done")
                self.assertEqual(out.attempts, 0)
                self.assertIn("abc1234", out.summary)

                # 2) Epic task skips with 0 LLM calls
                epic_calls_before = len(provider.calls)
                epic = Task(board_id="b1", key="DEMO-2", version=1, title="Big epic", description="D", status="TO DO", task_type="Epic")
                out_epic = engine.execute(profile, epic)
                self.assertEqual(out_epic.status, "skipped_type")
                self.assertEqual(len(provider.calls), epic_calls_before)

                # 3) Low-confidence already_done fails safe to awaiting_approval
                def fake_low_conf(prompt, _schema):
                    body = json.loads(prompt.split("\nDATA\n", 1)[1])
                    return {
                        "context": body["context"],
                        "status": "already_done",
                        "confidence": 0.55,
                        "rationale": "maybe fixed",
                        "evidence_commits": [],
                        "evidence_paths": [],
                        "remaining_scope": "",
                        "recommended_complexity": "low",
                    }

                router_low = ModelRouter(_catalog(), lambda _t: FakeProvider(fake_low_conf), budgets=budgets)
                engine_low = WorkflowEngine(
                    router=router_low,
                    runner=_NonReproRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    auditor=TicketAuditor(router_low),
                )
                out_low = engine_low.execute(profile, Task(board_id="b1", key="DEMO-3", version=1, title="T", description="D", status="TO DO"))
                self.assertEqual(out_low.status, "awaiting_approval")

                # 4) Active developer branch triggers needs_approval with 0 LLM calls
                git_run(repo, "branch", "dev/DEMO-4-work")
                dev_prov = FakeProvider(fake_done)
                dev_auditor = TicketAuditor(ModelRouter(_catalog(), lambda _t: dev_prov, budgets=budgets))
                rep = dev_auditor.audit_dry_run(
                    profile,
                    Task(board_id="b1", key="DEMO-4", version=1, title="T", description="D", status="TO DO"),
                    run_id="dry-4",
                )
                self.assertEqual(rep.verdict.status, "needs_approval")
                self.assertEqual(len(dev_prov.calls), 0)
            finally:
                store.close()

    def test_scope_sizing_risk_path_gate_and_repro_first_not_reproducible(self):
        self.assertEqual(compute_effective_complexity("low", {"a": {"f1": "x", "f2": "y"}}), "low")
        self.assertEqual(compute_effective_complexity("low", {"a": {"f1": "x"}, "b": {"f2": "y"}}), "medium")
        self.assertEqual(
            compute_effective_complexity("low", {"a": {f"f{i}": "x" for i in range(6)}}),
            "high",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Risk path pauses for approval
            risk_repo = root / "risk"
            _init_repo(risk_repo, {"db/migrations/001_init.sql": "CREATE TABLE t(id INT);\n"})
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                risk_profile = ProjectProfile(
                    id="risk-proj",
                    repos={"db": RepoConfig(alias="db", path=risk_repo, edit_paths=("db/**",))},
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    autonomy=AutonomyPolicy(skip_intermediate_approvals=False),
                    backlog=BacklogPolicy(audit_required=False, risk_paths=("**/migrations/**",)),
                )
                dummy_router = ModelRouter(_catalog(), lambda _t: FakeProvider(lambda p, s: {}), budgets=budgets)
                risk_engine = WorkflowEngine(
                    router=dummy_router,
                    runner=_NonReproRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_risk = risk_engine.execute(
                    risk_profile,
                    Task(board_id="b1", key="R-1", version=1, title="Migrate", description="D", status="TO DO"),
                )
                self.assertEqual(out_risk.status, "awaiting_approval")
                self.assertTrue(out_risk.approval_id)

                # 2) Repro-first short-circuit when repro already passes on base HEAD
                bug_repo = root / "bug"
                _init_repo(bug_repo, {"src/calc.py": "def add(a, b):\n    return a + b\n"})
                bug_profile = ProjectProfile(
                    id="bug-proj",
                    repos={
                        "app": RepoConfig(
                            alias="app",
                            path=bug_repo,
                            edit_paths=("src/**",),
                            repro_command="python3 -B -m unittest $AUTOFIXER_REPRO_FILES",
                            verify_commands=("python3 -B -m unittest tests/test_base.py",),
                        )
                    },
                    tracker=TrackerConfig(board_id="b2", type="memory"),
                    models=ModelPolicy(max_attempts=3),
                    backlog=BacklogPolicy(audit_required=False),
                )
                repro_payloads: list[dict] = []

                def stage_handler(prompt, _schema):
                    body = json.loads(prompt.split("\nDATA\n", 1)[1])
                    stage = body["stage"]
                    if stage == "analysis":
                        return {"context": body["context"], "cause": "add bug", "locations": ["app/src/calc.py"]}
                    if stage == "plan":
                        return {"context": body["context"], "plan": "fix add", "paths": ["app/src/calc.py"]}
                    if stage == "repro_test":
                        repro_payloads.append(body["payload"])
                        return {"context": body["context"], "files": [{"repo": "app", "path": "tests/test_r.py", "content": "assert True\n"}]}
                    return {
                        "context": body["context"],
                        "edits": [{"repo": "app", "path": "src/calc.py", "old": "return a + b", "new": "return a + b + 0"}],
                    }

                bug_router = ModelRouter(_catalog(), lambda _t: FakeProvider(stage_handler), budgets=budgets)
                bug_engine = WorkflowEngine(
                    router=bug_router,
                    runner=_NonReproRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_bug = bug_engine.execute(
                    bug_profile,
                    Task(board_id="b2", key="B-1", version=1, title="Add wrong", description="D", status="TO DO"),
                    work_type="bug",
                )
                self.assertEqual(out_bug.status, "not_reproducible")
                self.assertEqual(out_bug.attempts, 1)
                self.assertEqual(
                    repro_payloads[0]["repro_policy"]["app"]["repro_command"],
                    "python3 -B -m unittest $AUTOFIXER_REPRO_FILES",
                )
            finally:
                store.close()

    def test_apply_outcome_to_board_moves_awaiting_approval_into_approval_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "app"
            repo.mkdir()
            cfg = TrackerConfig(
                board_id="b1",
                type="memory",
                todo="TO DO",
                progress="IN PROGRESS",
                review="CODE REVIEW",
                rework="REWORK",
                approval="APPROVAL",
            )
            profile = ProjectProfile(
                id="demo",
                repos={"app": RepoConfig(alias="app", path=repo, edit_paths=("src/**",))},
                tracker=cfg,
            )
            board = InMemoryTracker(cfg)
            t = Task(board_id="b1", key="DEMO-10", version=1, title="Migration", description="D", status="IN PROGRESS")
            board.seed(t)
            outcome = WorkflowOutcome(
                run_id="r1",
                status="awaiting_approval",
                summary="Sensitive paths require approval",
                approval_id="ap-123",
            )
            _apply_outcome_to_board(board, profile, t, outcome)
            updated = board.get_task("DEMO-10")
            self.assertEqual(updated.status, "APPROVAL")
            self.assertIn("ap-123", board.comments_for("DEMO-10")[0])

            # already_done and obsolete transition directly to configured done column (not rework)
            t_done = Task(board_id="b1", key="DEMO-11", version=1, title="Old", description="D", status="IN PROGRESS")
            t_obs = Task(board_id="b1", key="DEMO-12", version=1, title="Obs", description="D", status="IN PROGRESS")
            board.seed(t_done)
            board.seed(t_obs)
            _apply_outcome_to_board(board, profile, t_done, WorkflowOutcome(run_id="r2", status="already_done", summary="Already fixed"))
            _apply_outcome_to_board(board, profile, t_obs, WorkflowOutcome(run_id="r3", status="obsolete", summary="Obsolete"))
            self.assertEqual(board.get_task("DEMO-11").status, "DONE")
            self.assertEqual(board.get_task("DEMO-12").status, "DONE")


if __name__ == "__main__":
    unittest.main()
