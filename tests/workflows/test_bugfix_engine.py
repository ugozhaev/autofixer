import json
from pathlib import Path
import tempfile
import unittest

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.core.receipts import ReceiptStore
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.runners.base import LocalSandboxRunner
from autofixer.vcs.workspace import git_run
from autofixer.workflows.engine import WorkflowEngine


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", "main")
    for rel, body in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")


class TestBugfixEngine(unittest.TestCase):
    def test_multi_repo_bugfix_with_reviewer_rejection_and_escalation_publishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(
                root / "api",
                {
                    "src/calc.py": "def price(n):\n    return n * 2\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            _init_repo(
                root / "web",
                {
                    "src/label.py": "LABEL = 'v1'\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            profile = ProjectProfile(
                id="suite",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=root / "api",
                        base="main",
                        read_paths=("src/**",),
                        edit_paths=("src/**/*.py",),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                    "web": RepoConfig(
                        alias="web",
                        path=root / "web",
                        base="main",
                        read_paths=("src/**",),
                        edit_paths=("src/**/*.py",),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                },
                models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", escalation=True, max_attempts=3),
            )
            catalog = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "fast": TierSpec("fast", "fake", "model-fast"),
                    "mid": TierSpec("mid", "fake", "model-mid"),
                    "strong": TierSpec("strong", "fake", "model-strong"),
                    "rev": TierSpec("rev", "fake", "model-reviewer"),
                },
            )
            review_calls = [0]
            executor_models: list[str] = []

            def factory(tier: TierSpec):
                def handle(prompt: str, schema: dict):
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    ctx = data["context"]
                    if "approved" in schema["properties"]:
                        review_calls[0] += 1
                        if review_calls[0] == 1:
                            return {"context": ctx, "approved": False, "summary": "missing web label update", "findings": ["update web/src/label.py"]}
                        return {"context": ctx, "approved": True, "summary": "consistent across api and web", "findings": []}
                    executor_models.append(tier.model)
                    stage = data["stage"]
                    attempt = data["attempt"]
                    if stage == "analysis":
                        return {"context": ctx, "cause": "wrong multiplier", "locations": ["api/src/calc.py", "web/src/label.py"]}
                    if stage == "plan":
                        paths = ["api/src/calc.py"] if attempt == 1 else ["api/src/calc.py", "web/src/label.py"]
                        return {"context": ctx, "plan": "fix multiplier", "paths": paths}
                    if stage == "repro_test":
                        return {
                            "context": ctx,
                            "files": [
                                {
                                    "repo": "api",
                                    "path": "tests/test_repro.py",
                                    "content": "import unittest\nfrom src.calc import price\nclass R(unittest.TestCase):\n    def test_p(self): self.assertEqual(price(3), 9)\n",
                                }
                            ],
                        }
                    if stage == "edit":
                        edits = [{"repo": "api", "path": "src/calc.py", "old": "return n * 2", "new": "return n * 3"}]
                        if attempt >= 2:
                            edits.append({"repo": "web", "path": "src/label.py", "old": "LABEL = 'v1'", "new": "LABEL = 'v2'"})
                        return {"context": ctx, "edits": edits}
                    raise AssertionError(stage)

                return FakeProvider(handle, model=tier.model)

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                router = ModelRouter(catalog, factory, budgets=budgets)
                engine = WorkflowEngine(router=router, runner=LocalSandboxRunner(), store=store, journal=journal, budgets=budgets)
                task = Task(board_id="b1", key="SUITE-7", version=1, title="Price should triple", description="price(3) must return 9", status="IN PROGRESS")
                outcome = engine.execute(profile, task, work_type="bug", complexity="low", receipt_store=ReceiptStore(root / "suite.json"))

                self.assertTrue(outcome.success)
                self.assertEqual(outcome.attempts, 2)
                self.assertEqual(outcome.branch, "repair/suite-7-v1")
                self.assertEqual(set(outcome.commits), {"api", "web"})
                self.assertIn("model-fast", executor_models)
                self.assertIn("model-mid", executor_models)
                self.assertEqual(review_calls[0], 2)

                # Sensitive task is blocked before any model call
                pii_task = Task(board_id="b1", key="SUITE-8", version=1, title="Call +7 999 123-45-67", description="user@example.com", status="IN PROGRESS")
                rejected = engine.execute(profile, pii_task)
                self.assertEqual(rejected.status, "rejected")
            finally:
                store.close()

    def test_agentic_missing_mcp_capabilities_pauses_for_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root / "api", {"src/calc.py": "def price(n):\n    return n * 2\n"})
            profile = ProjectProfile(
                id="suite-mcp",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=root / "api",
                        base="main",
                        read_paths=("src/**",),
                        edit_paths=("src/**/*.py",),
                    ),
                },
                models=ModelPolicy(
                    low="fast",
                    medium="mid",
                    high="strong",
                    reviewer="rev",
                    escalation=True,
                    max_attempts=3,
                    agentic_executor=True,
                ),
            )
            catalog = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "fast": TierSpec("fast", "fake", "model-fast"),
                    "mid": TierSpec("mid", "fake", "model-mid"),
                    "strong": TierSpec("strong", "fake", "model-strong"),
                    "rev": TierSpec("rev", "fake", "model-reviewer"),
                },
            )
            calls = [0]

            def factory(tier: TierSpec):
                def handle(prompt: str, schema: dict):
                    calls[0] += 1
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    return {
                        "context": data["context"],
                        "cause": "Need live task metadata to verify counter",
                        "summary": "Cannot inspect task stats without read-only MCP method",
                        "edited_files": [],
                        "missing_mcp_capabilities": ["get_task_result_stats(task_id)"],
                    }

                return FakeProvider(handle, model=tier.model)

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                router = ModelRouter(catalog, factory, budgets=budgets)
                engine = WorkflowEngine(router=router, runner=LocalSandboxRunner(), store=store, journal=journal, budgets=budgets)
                task = Task(board_id="b1", key="SUITE-9", version=1, title="Task counter is 0", description="Check task 123", status="IN PROGRESS")
                outcome = engine.execute(profile, task, work_type="bug", complexity="low")

                self.assertEqual(outcome.status, "awaiting_approval")
                self.assertEqual(outcome.attempts, 1)
                self.assertEqual(calls[0], 1)
                self.assertIn("get_task_result_stats", outcome.summary)
                approvals = store.list_approvals()
                self.assertEqual(len(approvals), 1)
                self.assertEqual(approvals[0]["kind"], "mcp_capability_needed")
            finally:
                store.close()

    def test_agentic_timeout_preserves_partial_edits_into_next_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(
                root / "api",
                {
                    "src/a.py": "VAL_A = 1\n",
                    "src/b.py": "VAL_B = 1\n",
                },
            )
            profile = ProjectProfile(
                id="suite-carry",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=root / "api",
                        base="main",
                        read_paths=("src/**",),
                        edit_paths=("src/**/*.py",),
                    ),
                },
                models=ModelPolicy(
                    low="fast",
                    medium="mid",
                    high="strong",
                    reviewer="rev",
                    escalation=True,
                    max_attempts=2,
                    agentic_executor=True,
                ),
            )
            catalog = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "fast": TierSpec("fast", "fake", "model-fast"),
                    "mid": TierSpec("mid", "fake", "model-mid"),
                    "strong": TierSpec("strong", "fake", "model-strong"),
                    "rev": TierSpec("rev", "fake", "model-reviewer"),
                },
            )
            seen_attempt2_seeded_a: list[str] = []
            seen_attempt2_prompt: list[dict] = []
            edit_attempt = [0]

            from autofixer.llm.router import ModelRouter

            class _AgenticTestRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, allow_project_paused=False, agentic=None):
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    ctx = data["context"]
                    if "approved" in schema["properties"]:
                        from autofixer.llm.providers import ProviderResult
                        return ProviderResult(
                            reply={"context": ctx, "approved": True, "summary": "ok", "findings": []},
                            metadata={},
                            input_tokens=10,
                            output_tokens=10,
                        ), 0.0
                    edit_attempt[0] += 1
                    assert agentic is not None
                    if edit_attempt[0] == 1:
                        # Attempt 1 saves partial edit to src/a.py, then times out
                        (agentic.workspace_dir / "api/src/a.py").write_text("VAL_A = 2\n", encoding="utf-8")
                        raise OSError("author container timed out after 420 seconds")
                    # Attempt 2 must already see VAL_A = 2 on disk and previous_attempt_files_in_workspace in prompt
                    seen_attempt2_seeded_a.append((agentic.workspace_dir / "api/src/a.py").read_text(encoding="utf-8"))
                    seen_attempt2_prompt.append(data)
                    (agentic.workspace_dir / "api/src/b.py").write_text("VAL_B = 2\n", encoding="utf-8")
                    from autofixer.llm.providers import ProviderResult
                    return ProviderResult(
                        reply={
                            "context": ctx,
                            "cause": "updated both",
                            "summary": "finished b.py on top of preserved a.py",
                            "edited_files": ["api/src/a.py", "api/src/b.py"],
                            "missing_mcp_capabilities": [],
                        },
                        metadata={},
                        input_tokens=10,
                        output_tokens=10,
                    ), 0.0

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                router = _AgenticTestRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets)
                engine = WorkflowEngine(router=router, runner=LocalSandboxRunner(), store=store, journal=journal, budgets=budgets)
                task = Task(board_id="b1", key="SUITE-10", version=1, title="Update A and B", description="Set both to 2", status="IN PROGRESS")
                outcome = engine.execute(profile, task, work_type="bug", complexity="low", receipt_store=ReceiptStore(root / "carry.json"))

                self.assertTrue(outcome.success)
                self.assertEqual(outcome.attempts, 2)
                self.assertEqual(seen_attempt2_seeded_a, ["VAL_A = 2\n"])
                self.assertEqual(seen_attempt2_prompt[0].get("previous_attempt_files_in_workspace"), ["api/src/a.py"])
                # Final commit must include BOTH a.py (from attempt 1) and b.py (from attempt 2)
                diff = git_run(root / "api", "show", "--name-only", outcome.commits["api"]).decode("utf-8")
                self.assertIn("src/a.py", diff)
                self.assertIn("src/b.py", diff)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
