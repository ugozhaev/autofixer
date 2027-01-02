from pathlib import Path
import tempfile
import unittest

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import (
    AutonomyPolicy,
    CrossRepoConfig,
    DeliveryPolicy,
    FileEdit,
    ModelPolicy,
    PatchSet,
    ProjectProfile,
    RepoConfig,
    Task,
    TrackerConfig,
)
from autofixer.core.receipts import ReceiptStore
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider, ProviderResult
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.runners.base import LocalSandboxRunner
from autofixer.vcs.hosting.base import PRStatus, push_branch_for_pr
from autofixer.vcs.merge import evaluate_auto_merge_eligibility
from autofixer.vcs.patch import apply_edits
from autofixer.vcs.publish import check_merge_conflicts, publish_multi_repo
from autofixer.vcs.workspace import git_run, open_multi_repo_workspace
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


class TestWorkflowEngine(unittest.TestCase):
    def test_multi_repo_agentic_bugfix_with_reviewer_rejection_retry_and_raw_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api_repo = root / "api"
            web_repo = root / "web"
            _init_repo(
                api_repo,
                {
                    "src/calc.py": "def price(x):\n    return x * 2\n",
                    "tests/test_calc.py": "import unittest\nfrom src.calc import price\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(price(3), 9)\n",
                },
            )
            _init_repo(
                web_repo,
                {
                    "src/ui.py": "LABEL = 'v1'\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            profile = ProjectProfile(
                id="shop",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=api_repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                    "web": RepoConfig(
                        alias="web",
                        path=web_repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                },
                cross_repo=CrossRepoConfig(merge_order=("api", "web")),
                models=ModelPolicy(worker="w1", reviewer="rev1", fast="w1", max_attempts=3),
            )
            catalog = ModelCatalog(
                tiers={
                    "w1": TierSpec("w1", "fake", "m-worker"),
                    "rev1": TierSpec("rev1", "fake", "m-reviewer"),
                },
                network=NetworkConfig(),
            )
            seen_edit_prompts: list[str] = []
            rev_calls = [0]

            class _Router(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    assert schema == {}
                    if stage == "review":
                        rev_calls[0] += 1
                        if rev_calls[0] == 1:
                            return ProviderResult(
                                reply={"text": "REJECT\nAlso bump web LABEL to v2\n- web/src/ui.py still v1"},
                                metadata={}, input_tokens=20, output_tokens=10,
                            ), 0.01
                        return ProviderResult(
                            reply={"text": "APPROVE\nEverything looks clean and tested."},
                            metadata={}, input_tokens=20, output_tokens=10,
                        ), 0.01
                    assert agentic is not None
                    seen_edit_prompts.append(prompt)
                    if len(seen_edit_prompts) == 1:
                        (agentic.workspace_dir / "api/src/calc.py").write_text("def price(x):\n    return x * 3\n", encoding="utf-8")
                        return ProviderResult(
                            reply={"text": "Fixed price multiplier in api/src/calc.py"},
                            metadata={}, input_tokens=30, output_tokens=15,
                        ), 0.02
                    assert "return x * 3" in (agentic.workspace_dir / "api/src/calc.py").read_text(encoding="utf-8")
                    (agentic.workspace_dir / "web/src/ui.py").write_text("LABEL = 'v2'\n", encoding="utf-8")
                    return ProviderResult(
                        reply={"text": "Updated calc multiplier and bumped web LABEL to v2"},
                        metadata={}, input_tokens=30, output_tokens=15,
                    ), 0.02

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_Router(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                raw_desc = "Customer email alice@example.com reported price(3)==6 instead of 9"
                out = engine.execute(
                    profile,
                    Task(board_id="b1", key="SHOP-1", version=1, title="Fix price", description=raw_desc, status="IN PROGRESS"),
                    work_type="bug",
                    receipt_store=ReceiptStore(root / "shop.json"),
                )
                self.assertEqual(out.status, "published")
                self.assertEqual(out.attempts, 2)
                self.assertEqual(out.branch, "repair/shop-1-v1")
                self.assertEqual(set(out.commits.keys()), {"api", "web"})
                self.assertIn(raw_desc, seen_edit_prompts[0])
                self.assertEqual(store.load_patch_checkpoint("shop", "SHOP-1"), {})
            finally:
                store.close()

    def test_plain_text_reviewer_and_worker_fallback_kicks_in_on_attempt_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/app.py": "X = 1\n",
                    "tests/test_app.py": "import unittest\nfrom src.app import X\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(X, 2)\n",
                },
            )
            profile = ProjectProfile(
                id="fb-proj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    )
                },
                models=ModelPolicy(worker="w1", worker_fallback=("w2",), reviewer="rev1", fast="w1", max_attempts=3),
            )
            catalog = ModelCatalog(
                tiers={
                    "w1": TierSpec("w1", "fake", "m-worker-1"),
                    "w2": TierSpec("w2", "fake", "m-worker-2"),
                    "rev1": TierSpec("rev1", "fake", "m-reviewer"),
                },
                network=NetworkConfig(),
            )
            seen_worker_tiers: list[str] = []

            class _FallbackRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    assert schema == {}
                    if stage == "review":
                        return ProviderResult(
                            reply={"text": "**APPROVE**\nPatch sets X=2 cleanly and tests pass."},
                            metadata={}, input_tokens=10, output_tokens=5,
                        ), 0.01
                    assert agentic is not None
                    seen_worker_tiers.append(tier.name)
                    if tier.name == "w1":
                        (agentic.workspace_dir / "app/src/app.py").write_text("X = 999\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Tried setting X=999"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                    (agentic.workspace_dir / "app/src/app.py").write_text("X = 2\n", encoding="utf-8")
                    return ProviderResult(reply={"text": "Set X=2 to match test expectation"}, metadata={}, input_tokens=10, output_tokens=5), 0.01

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_FallbackRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(
                    profile,
                    Task(board_id="b1", key="FB-1", version=1, title="Fix X", description="Set X=2", status="TO DO"),
                )
                self.assertEqual(out.status, "published")
                self.assertEqual(out.attempts, 3)
                self.assertEqual(seen_worker_tiers, ["w1", "w1", "w2"])
            finally:
                store.close()

    def test_agentic_timeout_preserves_partial_edits_and_sqlite_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/a.py": "A = 1\n",
                    "src/b.py": "B = 1\n",
                    "tests/test_ab.py": "import unittest\nfrom src.a import A\nfrom src.b import B\nclass T(unittest.TestCase):\n    def test_ab(self): self.assertEqual((A, B), (2, 2))\n",
                },
            )
            profile = ProjectProfile(
                id="chk-proj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    )
                },
                models=ModelPolicy(worker="w1", reviewer="rev1", fast="w1", max_attempts=2),
            )
            catalog = ModelCatalog(
                tiers={
                    "w1": TierSpec("w1", "fake", "m-worker"),
                    "rev1": TierSpec("rev1", "fake", "m-rev"),
                },
                network=NetworkConfig(),
            )
            edit_calls = [0]

            class _TimeoutRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    if stage == "review":
                        return ProviderResult(reply={"text": "APPROVE\nok"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                    assert agentic is not None
                    edit_calls[0] += 1
                    if edit_calls[0] == 1:
                        (agentic.workspace_dir / "app/src/a.py").write_text("A = 2\n", encoding="utf-8")
                        raise OSError("agentic command timed out")
                    assert (agentic.workspace_dir / "app/src/a.py").read_text(encoding="utf-8") == "A = 2\n"
                    assert "app/src/a.py" in prompt
                    (agentic.workspace_dir / "app/src/b.py").write_text("B = 2\n", encoding="utf-8")
                    return ProviderResult(reply={"text": "Set A=2 and B=2"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_TimeoutRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(
                    profile,
                    Task(board_id="b1", key="CHK-1", version=1, title="Set A and B to 2", description="Bump values", status="TO DO"),
                )
                self.assertEqual(out.status, "published")
                self.assertEqual(out.attempts, 2)
                self.assertEqual(store.load_patch_checkpoint("chk-proj", "CHK-1"), {})
            finally:
                store.close()

    def test_in_place_pr_conflict_resolution_updates_existing_pr_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mcp_remote = root / "mcp-origin.git"
            web_remote = root / "web-origin.git"
            git_run(root, "init", "--bare", str(mcp_remote))
            git_run(root, "init", "--bare", str(web_remote))

            mcp_local = root / "mcp"
            web_local = root / "web"
            _init_repo(
                mcp_local,
                {
                    "src/clean.py": "CLEAN = 1\n",
                    "src/reg.py": "TOOLS = ['a']\n",
                    "tests/test_reg.py": "import unittest\nfrom src.reg import TOOLS\nclass T(unittest.TestCase):\n    def test_t(self): self.assertIn('a', TOOLS)\n",
                },
            )
            _init_repo(web_local, {"src/web.py": "WEB = 1\n"})
            git_run(mcp_local, "remote", "add", "origin", str(mcp_remote))
            git_run(mcp_local, "push", "-u", "origin", "main")
            git_run(web_local, "remote", "add", "origin", str(web_remote))
            git_run(web_local, "push", "-u", "origin", "main")

            profile = ProjectProfile(
                id="conflict-e2e",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "mcp": RepoConfig(
                        alias="mcp",
                        path=mcp_local,
                        base="origin/main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                        delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", repo="org/mcp", target_branch="main"),
                    ),
                    "web": RepoConfig(
                        alias="web",
                        path=web_local,
                        base="origin/main",
                        read_paths=("src/**",),
                        delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="main"),
                    ),
                },
                models=ModelPolicy(worker="w1", reviewer="rev1", fast="w1", max_attempts=2),
            )
            with open_multi_repo_workspace(profile, "DEMO-811", 2) as ws_init:
                p_init = apply_edits(
                    profile,
                    ws_init.files_by_repo(),
                    [
                        FileEdit("mcp", "src/clean.py", "CLEAN = 1", "CLEAN = 2"),
                        FileEdit("mcp", "src/reg.py", "TOOLS = ['a']", "TOOLS = ['a', 'geo']"),
                        FileEdit("web", "src/web.py", "WEB = 1", "WEB = 2"),
                    ],
                )
                pub_init = publish_multi_repo(profile, ws_init.bases, p_init, "DEMO-811", 2)
                push_branch_for_pr(profile.repos["mcp"], pub_init.branch)
                push_branch_for_pr(profile.repos["web"], pub_init.branch)

            other_mcp = root / "other-mcp"
            git_run(root, "clone", "-b", "main", str(mcp_remote), str(other_mcp))
            (other_mcp / "src/reg.py").write_text("TOOLS = ['a', 'limits']\n", encoding="utf-8")
            git_run(other_mcp, "add", "src/reg.py")
            git_run(other_mcp, "commit", "-m", "merge upstream")
            git_run(other_mcp, "push", "origin", "main")

            catalog = ModelCatalog(
                tiers={
                    "w1": TierSpec("w1", "fake", "m-worker"),
                    "rev1": TierSpec("rev1", "fake", "m-review"),
                },
                network=NetworkConfig(mode="direct"),
            )
            store = StateStore(root / "state.db")
            try:
                prior_prs = {
                    "mcp": "https://git.example.com/org/mcp/pulls/44",
                    "web": "https://bitbucket.org/org/web/pull-requests/4408",
                }
                store.upsert_run(
                    run_id="prior-811-v2",
                    project_id="conflict-e2e",
                    board_id="b1",
                    task_key="DEMO-811",
                    task_version=2,
                    work_type="bug",
                    complexity="medium",
                    status="pr_conflict",
                    branch=pub_init.branch,
                    repos=pub_init.commits,
                    pr_urls=prior_prs,
                    diff_text="",
                    summary="Conflict on mcp/src/reg.py",
                )

                edit_calls = [0]
                opened_new_prs = [0]

                class _DummyHosting:
                    def open_draft_pr(self, **_kw):
                        opened_new_prs[0] += 1
                        raise AssertionError("Must update existing PR branch in-place, not open duplicate PR")

                class _ConflictRouter(ModelRouter):
                    def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nConflict resolved cleanly"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        assert "MERGE CONFLICT RESOLUTION MODE" in prompt
                        assert "src/reg.py" in prompt
                        edit_calls[0] += 1
                        reg_path = agentic.workspace_dir / "mcp/src/reg.py"
                        if edit_calls[0] == 1:
                            return ProviderResult(reply={"text": "left markers"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        reg_path.write_text("TOOLS = ['a', 'limits', 'geo']\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Resolved conflict in mcp/src/reg.py"}, metadata={}, input_tokens=15, output_tokens=10), 0.01

                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_ConflictRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    hosting_factory=lambda _prov: _DummyHosting(),
                )
                out = engine.execute(
                    profile,
                    Task(board_id="b1", key="DEMO-811", version=4, title="Geo region validation", description="Fix geo", status="TO DO"),
                    work_type="bug",
                    complexity="medium",
                )
                self.assertTrue(out.success)
                self.assertEqual(out.attempts, 1)
                self.assertEqual(out.branch, pub_init.branch)
                self.assertEqual(out.pr_urls, prior_prs)
                self.assertEqual(opened_new_prs[0], 0)
                self.assertEqual(out.commits["web"], pub_init.commits["web"])
                self.assertNotEqual(out.commits["mcp"], pub_init.commits["mcp"])
                chk = check_merge_conflicts(profile.repos["mcp"], pub_init.branch, fetch=True)
                self.assertFalse(chk.has_conflicts)
            finally:
                store.close()

    def test_workspace_setup_error_fails_run_cleanly_without_crashing_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(repo, {"src/mod.py": "X = 1\n"})
            profile = ProjectProfile(
                id="ws-err",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=repo,
                        base="team/missing-branch",
                        read_paths=("src/**",),
                    )
                },
            )
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                catalog = ModelCatalog(
                    tiers={"w1": TierSpec(name="w1", provider="fake", model="m-worker")},
                    network=NetworkConfig(),
                )
                engine = WorkflowEngine(
                    router=ModelRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(
                    profile,
                    Task(board_id="b1", key="WS-1", version=1, title="Test workspace error", description="Desc", status="TO DO"),
                )
                self.assertEqual(out.status, "failed")
                self.assertIn("Workspace setup failed", out.summary)
                self.assertIn("refs/heads/team/missing-branch", out.summary)
                run_row = store.get_run(out.run_id)
                self.assertIsNotNone(run_row)
                assert run_row is not None
                self.assertEqual(run_row["status"], "failed")
                self.assertTrue(bool(run_row["started_at"]))
                self.assertTrue(bool(run_row["finished_at"]))
                self.assertGreater(float(run_row["duration_seconds"]), 0.0)
            finally:
                store.close()

    def test_auto_merge_policies_and_sequential_multi_repo_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api_repo = root / "api"
            web_repo = root / "web"
            _init_repo(api_repo, {"src/a.py": "VAL = 1\n", "tests/test_a.py": "import unittest\nfrom src.a import VAL\nclass T(unittest.TestCase):\n    def test_a(self): self.assertGreaterEqual(VAL, 1)\n"})
            _init_repo(web_repo, {"src/b.py": "VAL = 1\n", "tests/test_b.py": "import unittest\nfrom src.b import VAL\nclass T(unittest.TestCase):\n    def test_b(self): self.assertGreaterEqual(VAL, 1)\n"})

            base_prof = ProjectProfile(
                id="am-proj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(alias="api", path=api_repo, delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/api", target_branch="main")),
                    "web": RepoConfig(alias="web", path=web_repo, delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/web", target_branch="main")),
                },
                cross_repo=CrossRepoConfig(merge_order=("api", "web")),
                autonomy=AutonomyPolicy(auto_merge="off"),
            )
            small_patch = PatchSet(files_by_repo={"api": {"src/a.py": "VAL = 2\n"}}, unified_diff="+VAL = 2\n-VAL = 1\n")
            self.assertFalse(evaluate_auto_merge_eligibility(base_prof, patch=small_patch, work_type="bug", verify_passed=True, review_approved=True, pr_urls={"api": "https://example/pr/1"}).eligible)

            guarded_prof = ProjectProfile(
                id="am-guard",
                tracker=base_prof.tracker,
                repos=base_prof.repos,
                autonomy=AutonomyPolicy(auto_merge="all", require_human_merge_paths=("**/a.py",)),
            )
            dec_guard = evaluate_auto_merge_eligibility(guarded_prof, patch=small_patch, work_type="feature", verify_passed=True, review_approved=True, pr_urls={"api": "https://example/pr/1"})
            self.assertFalse(dec_guard.eligible)
            self.assertIn("api/src/a.py", dec_guard.matched_paths)

            all_prof = ProjectProfile(
                id="am-all",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api", path=api_repo, base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                        delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/api", target_branch="main"),
                    ),
                    "web": RepoConfig(
                        alias="web", path=web_repo, base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                        delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/web", target_branch="main"),
                    ),
                },
                cross_repo=CrossRepoConfig(merge_order=("api", "web")),
                autonomy=AutonomyPolicy(auto_merge="all"),
                models=ModelPolicy(worker="w1", reviewer="rev1", fast="w1"),
            )
            catalog = ModelCatalog(
                tiers={
                    "w1": TierSpec("w1", "fake", "m-worker"),
                    "rev1": TierSpec("rev1", "fake", "m-rev"),
                },
                network=NetworkConfig(),
            )
            merged_order: list[str] = []
            post_hooks: list[tuple[str, str, str]] = []

            class _FakeHosting:
                def open_draft_pr(self, *, repo_cfg, branch, title, body, sibling_prs=None, merge_order=()):
                    return f"https://example.org/{repo_cfg.alias}/pull/1"

                def get_pr_status(self, *, repo_cfg, pr_url):
                    return PRStatus(number=1, state="open", merged=False, mergeable=True, draft=False)

                def merge_pr(self, *, repo_cfg, pr_url):
                    merged_order.append(repo_cfg.alias)
                    return {"sha": "abc123"}

            class _AutoMergeRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    if stage == "review":
                        return ProviderResult(reply={"text": "APPROVE\nLGTM"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                    assert agentic is not None
                    (agentic.workspace_dir / "api/src/a.py").write_text("VAL = 2\n", encoding="utf-8")
                    (agentic.workspace_dir / "web/src/b.py").write_text("VAL = 2\n", encoding="utf-8")
                    return ProviderResult(reply={"text": "Updated VAL to 2 across api and web"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_AutoMergeRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    hosting_factory=lambda _p: _FakeHosting(),
                    merge_post_hook=lambda pid, tk, prs, actor: (post_hooks.append((pid, tk, actor)) or {"unblocked": []}),
                )
                out = engine.execute(
                    all_prof,
                    Task(board_id="b1", key="AM-1", version=1, title="Bump VAL", description="Update VAL to 2", status="TO DO"),
                    work_type="feature",
                    receipt_store=ReceiptStore(root / "am.json"),
                )
                self.assertEqual(out.status, "merged")
                self.assertTrue(out.success)
                self.assertEqual(merged_order, ["api", "web"])
                self.assertEqual(post_hooks, [("am-all", "AM-1", "autofixer:auto_merge")])
                run_row = store.get_run(out.run_id)
                self.assertEqual(run_row["status"], "merged")
            finally:
                store.close()

    def test_single_pass_triage_defers_feature_preserving_raw_text_and_tracks_live_stages(self):
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_repo = root / "app"
            _init_repo(app_repo, {"src/mod.py": "X = 1\n"})
            prof = ProjectProfile(
                id="demo",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=app_repo)},
                models=ModelPolicy(worker="worker", reviewer="rev", fast="fast", max_attempts=3),
            )
            catalog = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "fast": TierSpec("fast", "fake", "m-fast"),
                    "worker": TierSpec("worker", "fake", "m-worker"),
                    "rev": TierSpec("rev", "fake", "m-rev"),
                },
            )
            tracker = InMemoryTracker(prof.tracker)
            raw_task = Task(
                board_id="b1",
                key="DEMO-1",
                version=1,
                title="нужна выгрузка в pdf",
                description="Пользователь просит добавить экспорт отчёта в PDF",
                status="Не размечено",
            )
            tracker.seed(raw_task)

            class _DeferRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    return (
                        ProviderResult(
                            reply={
                                "text": (
                                    "TICKET_TITLE: Добавить экспорт отчёта в PDF\n"
                                    "TICKET_TYPE: Feature\n"
                                    "TICKET_PRIORITY: Medium\n"
                                    "TICKET_ACTION: defer\n"
                                    "TICKET_SUMMARY: Это новая продуктовая фича, требуется дизайн шаблона PDF."
                                )
                            },
                            metadata={},
                            input_tokens=15,
                            output_tokens=15,
                        ),
                        0.01,
                    )

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_DeferRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(prof, raw_task, tracker=tracker)
                self.assertEqual(out.status, "deferred")
                self.assertFalse(out.pr_urls)
                # External ticket remains completely untouched (no title/description rewrite, no column move, no comments)
                ext = tracker.get_task("DEMO-1")
                self.assertEqual(ext.title, "нужна выгрузка в pdf")
                self.assertEqual(ext.status, "Не размечено")
                self.assertEqual(ext.description, raw_task.description)
                self.assertEqual(ext.comments, ())
                # Internal state records deferred stage and cleaned title; re-syncing external TODO does NOT reset stage
                self.assertEqual(store.get_run(out.run_id)["status"], "deferred")
                it_row = store.get_internal_task("b1", "DEMO-1")
                self.assertIsNotNone(it_row)
                self.assertEqual(it_row["stage"], "deferred")
                self.assertEqual(it_row["title"], "Добавить экспорт отчёта в PDF")
                resynced = store.sync_external_task("b1", "DEMO-1", project_id="demo", title=ext.title, board_status="TO DO")
                self.assertEqual(resynced["stage"], "deferred")
                self.assertEqual(store.list_internal_tasks(board_id="b1", stages=("unlabeled", "ready")), [])

                # Moving deferred task back to ready and passing started_as_ready=True (as cli.py does after
                # marking in_progress) disables allow_defer so the worker executes instead of re-deferring.
                store.set_internal_task_stage("b1", "DEMO-1", "in_progress", project_id="demo")
                seen_allow_defer: list[bool] = []
                orig_run_edit = engine.stages.run_agentic_edit

                def _spy_run_edit(*args, **kwargs):
                    seen_allow_defer.append(bool(kwargs.get("allow_defer")))
                    return orig_run_edit(*args, **kwargs)

                engine.stages.run_agentic_edit = _spy_run_edit  # type: ignore[method-assign]
                out_ready = engine.execute(prof, raw_task, tracker=tracker, started_as_ready=True)
                self.assertTrue(seen_allow_defer)
                self.assertTrue(all(v is False for v in seen_allow_defer))
                self.assertNotEqual(out_ready.status, "deferred")
            finally:
                store.close()

    def test_ticket_bound_workspace_resumes_worker_and_reviewer_sessions_and_cleans_up_on_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_repo = root / "app"
            _init_repo(app_repo, {"src/mod.py": "def calc(x):\n    return x\n"})
            prof = ProjectProfile(
                id="ctxproj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=app_repo)},
                models=ModelPolicy(worker="agy-w", reviewer="agy-r", fast="fast", max_attempts=3),
            )
            catalog = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "fast": TierSpec("fast", "fake", "m-fast"),
                    "agy-w": TierSpec("agy-w", "agy", "gemini-4-neon-high"),
                    "agy-r": TierSpec("agy-r", "agy", "claude-opus-5-5-high"),
                },
            )
            seen_calls: list[tuple[str, str, str]] = []

            class _SessionRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    assert agentic is not None
                    seen_calls.append((stage, agentic.resume_conversation_id, prompt[:120]))
                    if stage.startswith("edit_"):
                        if stage == "edit_1":
                            (agentic.workspace_dir / "app/src/mod.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
                            return (
                                ProviderResult(
                                    reply={"text": "Fixed calc to x + 1"},
                                    metadata={"conversation_id": "w-conv-1"},
                                    input_tokens=100,
                                    output_tokens=20,
                                ),
                                0.02,
                            )
                        (agentic.workspace_dir / "app/src/mod.py").write_text("def calc(x):\n    return x + 2\n", encoding="utf-8")
                        return (
                            ProviderResult(
                                reply={"text": "Updated calc to x + 2 per review"},
                                metadata={"conversation_id": "w-conv-1"},
                                input_tokens=30,
                                output_tokens=10,
                            ),
                            0.01,
                        )
                    if stage == "review":
                        if not agentic.resume_conversation_id:
                            return (
                                ProviderResult(
                                    reply={"text": "REJECT\n- Should add 2 instead of 1"},
                                    metadata={"conversation_id": "r-conv-1"},
                                    input_tokens=80,
                                    output_tokens=15,
                                ),
                                0.02,
                            )
                        return (
                            ProviderResult(
                                reply={"text": "APPROVE\nPrevious finding resolved cleanly."},
                                metadata={"conversation_id": "r-conv-1"},
                                input_tokens=25,
                                output_tokens=10,
                            ),
                            0.01,
                        )
                    raise AssertionError(f"unexpected stage {stage}")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_SessionRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                task = Task(board_id="b1", key="CTX-1", version=1, title="Fix calc", description="Return x + 2", status="TO DO")
                out = engine.execute(prof, task, receipt_store=ReceiptStore(root / "ctx.json"))
                self.assertEqual(out.status, "published")

                # Verify attempt 2 resumed BOTH worker (w-conv-1) and reviewer (r-conv-1) sessions with delta prompts
                self.assertEqual([c[0] for c in seen_calls], ["edit_1", "review", "edit_2", "review"])
                self.assertEqual(seen_calls[0][1], "")
                self.assertEqual(seen_calls[1][1], "")
                self.assertEqual(seen_calls[2][1], "w-conv-1")
                self.assertIn("Should add 2 instead of 1", seen_calls[2][2])
                self.assertEqual(seen_calls[3][1], "r-conv-1")

                # Task context + workspace + reviewer session persisted on disk while awaiting merge
                tctx = store.get_task_context("ctxproj", "CTX-1")
                assert tctx is not None
                self.assertEqual(tctx["worker_conversation_id"], "w-conv-1")
                self.assertEqual(tctx["worker_turns"], 2)
                self.assertEqual(tctx["reviewer_conversation_id"], "r-conv-1")
                self.assertEqual(tctx["reviewer_turns"], 2)
                self.assertIn("Previous finding resolved", tctx["handoff_summary"])
                task_dir = Path(tctx["task_dir"])
                self.assertTrue((task_dir / "workspace" / "app" / "src" / "mod.py").is_file())
                self.assertTrue((task_dir / "gemini").is_dir())
                self.assertTrue((task_dir / "reviewer" / "gemini").is_dir())

                # Cleanup removes both SQLite context and disk directory once task reaches done
                engine._cleanup_ticket_context("ctxproj", "CTX-1")
                self.assertIsNone(store.get_task_context("ctxproj", "CTX-1"))
                self.assertFalse(task_dir.exists())
            finally:
                store.close()

    def test_already_done_triage_marks_done_without_editing_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(repo, {"src/mod.py": "FLAG_SUPPORTED = True\n"})
            prof = ProjectProfile(
                id="adproj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=repo, base="main")},
                models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=2),
            )
            catalog = ModelCatalog(
                tiers={"w1": TierSpec("w1", "fake", "m-w")},
                network=NetworkConfig(),
            )
            seen_prompts: list[str] = []

            class _AlreadyDoneRouter(ModelRouter):
                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                    seen_prompts.append(prompt)
                    return (
                        ProviderResult(
                            reply={
                                "text": (
                                    "TICKET_TITLE: Поддержка флага\n"
                                    "TICKET_TYPE: Bug\n"
                                    "TICKET_ACTION: already_done\n"
                                    "TICKET_SUMMARY: FLAG_SUPPORTED уже реализован в src/mod.py.\n"
                                )
                            },
                            metadata={},
                            input_tokens=40,
                            output_tokens=15,
                        ),
                        0.01,
                    )

            store = StateStore(root / "state.db")
            try:
                store.set_internal_task_stage(
                    "b1",
                    "DONE-1",
                    "in_progress",
                    project_id="adproj",
                    title="Поддержка флага",
                )
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_AlreadyDoneRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(
                    prof,
                    Task(board_id="b1", key="DONE-1", version=1, title="Поддержка флага", description="Нужно добавить FLAG_SUPPORTED", status="TO DO"),
                    work_type="bug",
                )
                self.assertEqual(out.status, "already_done")
                self.assertEqual(out.branch, "")
                self.assertEqual(out.commits, {})
                self.assertIn("already_done", seen_prompts[0])
                run_row = store.get_run(out.run_id)
                assert run_row is not None
                self.assertEqual(run_row["status"], "already_done")
                self.assertIn("FLAG_SUPPORTED", run_row["summary"])
                itask = store.get_internal_task("b1", "DONE-1")
                assert itask is not None
                self.assertEqual(itask["stage"], "done")
            finally:
                store.close()

    def test_safe_auto_merge_blacklist_forbidden_topics_staging_hook_and_revert_chain(self):
        from autofixer.vcs.merge import create_revert_pr_chain
        from autofixer.workflows.hooks import run_external_check_hook

        # 1) External check hook: JSON pass/fail, non-JSON fallback, timeout
        ok_res = run_external_check_hook(
            'python3 -c \'import json,sys; d=json.load(sys.stdin); print(json.dumps({"ok": True, "summary": "ok " + d["task_key"]}))\'',
            {"task_key": "T-1"},
            timeout_s=10,
        )
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.summary, "ok T-1")

        fail_res = run_external_check_hook(
            'python3 -c \'import json; print(json.dumps({"ok": False, "summary": "500 on /api"}))\'',
            {"task_key": "T-1"},
            timeout_s=10,
        )
        self.assertFalse(fail_res.ok)
        self.assertIn("500 on /api", fail_res.summary)

        to_res = run_external_check_hook("sleep 2", {}, timeout_s=1)
        self.assertFalse(to_res.ok)
        self.assertTrue(to_res.timed_out)

        # 2) Safe auto-merge eligibility: allows routine prod+test, blocks migrations, sensitive paths, staging fail, circuit breaker
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/app.py": "X = 1\n",
                    "src/tariffs/calc.py": "RATE = 10\n",
                    "db/migrations/001.sql": "SELECT 1;\n",
                    "tests/test_app.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            prof = ProjectProfile(
                id="safeproj",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=repo,
                        base="main",
                        delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/app", target_branch="main"),
                    )
                },
                autonomy=AutonomyPolicy(
                    auto_merge="safe",
                    forbidden_topics=("биллинг", "billing"),
                    require_human_merge_paths=("**/tariffs/**",),
                ),
            )
            p_routine = PatchSet(
                files_by_repo={"app": {"src/app.py": "X = 2\n", "tests/test_app.py": "# ok\n"}},
                unified_diff="",
            )
            d_ok = evaluate_auto_merge_eligibility(
                prof, patch=p_routine, work_type="bug", verify_passed=True, review_approved=True,
                pr_urls={"app": "https://github.com/org/app/pull/1"}, staging_passed=True,
            )
            self.assertTrue(d_ok.eligible)
            self.assertEqual(d_ok.prod_files_count, 1)
            self.assertEqual(d_ok.test_files_count, 1)

            d_stg = evaluate_auto_merge_eligibility(
                prof, patch=p_routine, work_type="bug", verify_passed=True, review_approved=True,
                pr_urls={"app": "https://github.com/org/app/pull/1"}, staging_passed=False,
            )
            self.assertFalse(d_stg.eligible)
            self.assertIn("staging", d_stg.reason)

            d_cb = evaluate_auto_merge_eligibility(
                prof, patch=p_routine, work_type="bug", verify_passed=True, review_approved=True,
                pr_urls={"app": "https://github.com/org/app/pull/1"}, circuit_breaker_tripped=True,
            )
            self.assertFalse(d_cb.eligible)
            self.assertIn("circuit breaker", d_cb.reason)

            p_tariff = PatchSet(files_by_repo={"app": {"src/tariffs/calc.py": "RATE = 11\n"}}, unified_diff="")
            d_tar = evaluate_auto_merge_eligibility(
                prof, patch=p_tariff, work_type="bug", verify_passed=True, review_approved=True,
                pr_urls={"app": "https://github.com/org/app/pull/2"},
            )
            self.assertFalse(d_tar.eligible)
            self.assertIn("app/src/tariffs/calc.py", d_tar.matched_paths)

            p_mig = PatchSet(files_by_repo={"app": {"db/migrations/001.sql": "SELECT 2;\n"}}, unified_diff="")
            d_mig = evaluate_auto_merge_eligibility(
                prof, patch=p_mig, work_type="bug", verify_passed=True, review_approved=True,
                pr_urls={"app": "https://github.com/org/app/pull/3"},
            )
            self.assertFalse(d_mig.eligible)
            self.assertIn("app/db/migrations/001.sql", d_mig.matched_paths)

            # 3) Forbidden topic pre-check defers task before LLM invocation
            llm_called = [False]
            catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())

            class _FailIfCalledRouter(ModelRouter):
                def invoke(self, **_kw):
                    llm_called[0] = True
                    raise AssertionError("LLM must not be called for forbidden topic")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                engine = WorkflowEngine(
                    router=_FailIfCalledRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = engine.execute(
                    prof,
                    Task(board_id="b1", key="BILL-1", version=1, title="Ошибка биллинга при оплате", description="Списывает дважды", status="TO DO"),
                )
                self.assertEqual(out.status, "deferred")
                self.assertFalse(llm_called[0])
                self.assertIn("биллинг", out.summary)

                # 4) create_revert_pr_chain creates a clean revert branch & PR without touching main worktree
                (repo / "src/app.py").write_text("X = 999\n", encoding="utf-8")
                git_run(repo, "add", "src/app.py")
                git_run(repo, "commit", "-m", "bad fix")
                bad_sha = git_run(repo, "rev-parse", "HEAD").decode("utf-8").strip()

                opened_prs: list[tuple[str, str]] = []

                class _FakeHost:
                    def open_draft_pr(self, *, repo_cfg, branch, title, body, sibling_prs=None, merge_order=()):
                        opened_prs.append((branch, title))
                        return "https://github.com/org/app/pull/99"

                rev = create_revert_pr_chain(
                    prof,
                    run={"run_id": "run12345678", "task_key": "SAFE-7", "repos": {"app": bad_sha}},
                    reason="500 spike on /app",
                    hosting_factory=lambda _p: _FakeHost(),
                    push_remote=False,
                )
                self.assertTrue(rev["ok"], rev)
                self.assertEqual(rev["pr_urls"], {"app": "https://github.com/org/app/pull/99"})
                self.assertEqual(len(opened_prs), 1)
                reverted_content = git_run(repo, "show", f"{rev['branch']}:src/app.py").decode("utf-8")
                self.assertEqual(reverted_content, "X = 1\n")

                # 5) Word-start topic matching avoids substring false positives & test .sql fixtures do not block safe merge
                from autofixer.vcs.merge import match_forbidden_topic

                self.assertEqual(match_forbidden_topic("Fix display layout", ("pay",)), "")
                self.assertEqual(match_forbidden_topic("Ошибка оплаты картой", ("оплат",)), "оплат")
                p_test_sql = PatchSet(
                    files_by_repo={"app": {"src/app.py": "X = 2\n", "tests/fixtures/sample.sql": "SELECT 1;\n"}},
                    unified_diff="",
                )
                d_tsql = evaluate_auto_merge_eligibility(
                    prof, patch=p_test_sql, work_type="bug", verify_passed=True, review_approved=True,
                    pr_urls={"app": "https://github.com/org/app/pull/10"},
                )
                self.assertTrue(d_tsql.eligible)

                # 6) Staging failure inside attempt loop triggers rework with staging feedback, without publishing broken PR first
                (repo / "src/app.py").write_text("X = 1\n", encoding="utf-8")
                git_run(repo, "add", "src/app.py")
                git_run(repo, "commit", "-m", "reset X=1")
                stage_cmd = (
                    'python3 -c \'import json,sys; d=json.load(sys.stdin); '
                    'ok = ("X = 42" in d.get("unified_diff", "")); '
                    'print(json.dumps({"ok": ok, "summary": "staging green" if ok else "staging expected X=42"}))\''
                )
                prof_stage = ProjectProfile(
                    id="stgproj",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={
                        "app": RepoConfig(
                            alias="app",
                            path=repo,
                            base="main",
                            read_paths=("src/**", "tests/**"),
                            verify_commands=("python3 -m unittest discover -s tests",),
                        )
                    },
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                    autonomy=AutonomyPolicy(auto_merge="off", stage_verify_cmd=stage_cmd, stage_verify_timeout_s=15),
                )
                seen_edit_prompts: list[str] = []

                class _StageReworkRouter(ModelRouter):
                    def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nClean."}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        seen_edit_prompts.append(prompt)
                        val = "42" if len(seen_edit_prompts) >= 2 else "7"
                        (agentic.workspace_dir / "app/src/app.py").write_text(f"X = {val}\n", encoding="utf-8")
                        return ProviderResult(reply={"text": f"Set X={val}"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng2 = WorkflowEngine(
                    router=_StageReworkRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out2 = eng2.execute(
                    prof_stage,
                    Task(board_id="b1", key="STG-1", version=1, title="Set X to 42", description="Need 42", status="TO DO"),
                )
                self.assertEqual(out2.status, "published")
                self.assertEqual(out2.attempts, 2)
                self.assertIn("staging expected X=42", seen_edit_prompts[1])
            finally:
                store.close()

    def test_engine_defers_on_llm_outage_auth_expiry_and_staging_infra_without_burning_attempts(self):
        from autofixer.core.resilience import clear_backoff_flag, read_backoff_flag

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/app.py": "X = 1\n",
                    "tests/test_app.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())

                # 1) Staging hook infra outage defers immediately (1 attempt, per-task backoff, NO global LLM backoff)
                infra_cmd = (
                    'python3 -c \'import json; print(json.dumps({"ok": False, "infra_error": True, "summary": "staging SSH unreachable"}))\' && exit 1'
                )
                prof_stg = ProjectProfile(
                    id="p-res",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={
                        "app": RepoConfig(
                            alias="app",
                            path=repo,
                            base="main",
                            read_paths=("src/**", "tests/**"),
                            verify_commands=("python3 -m unittest discover -s tests",),
                        )
                    },
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                    autonomy=AutonomyPolicy(auto_merge="off", stage_verify_cmd=infra_cmd, stage_verify_timeout_s=15),
                )
                edit_calls = {"n": 0}

                class _OkRouter(ModelRouter):
                    def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nClean."}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        edit_calls["n"] += 1
                        (agentic.workspace_dir / "app/src/app.py").write_text("X = 2\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Set X=2"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng1 = WorkflowEngine(
                    router=_OkRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out1 = eng1.execute(
                    prof_stg,
                    Task(board_id="b1", key="INF-1", version=1, title="Set X to 2", description="Fix", status="TO DO"),
                )
                self.assertEqual(out1.status, "deferred_infra")
                self.assertEqual(out1.attempts, 1)
                self.assertEqual(edit_calls["n"], 1)
                self.assertIsNotNone(read_backoff_flag(store, "infra_backoff:p-res:INF-1"))
                self.assertIsNone(read_backoff_flag(store, "infra_backoff:llm"))
                # Saved checkpoint preserved for seamless resume
                self.assertIsNotNone(store.get_flag("checkpoint:p-res:INF-1"))

                # 2) LLM auth_expired defers immediately and sets global infra_backoff:llm with kind=auth_expired
                llm_calls = {"n": 0}

                class _AuthFailRouter(ModelRouter):
                    def invoke(self, **_kw):
                        llm_calls["n"] += 1
                        raise OSError("401 Unauthorized: token expired, login required")

                prof_llm = ProjectProfile(
                    id="p-res",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={"app": RepoConfig(alias="app", path=repo, base="main", read_paths=("src/**", "tests/**"))},
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                )
                eng2 = WorkflowEngine(
                    router=_AuthFailRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out2 = eng2.execute(
                    prof_llm,
                    Task(board_id="b1", key="INF-2", version=1, title="Fix bug", description="Fix", status="TO DO"),
                )
                self.assertEqual(out2.status, "deferred_infra")
                self.assertEqual(out2.attempts, 1)
                self.assertEqual(llm_calls["n"], 1)
                glob = read_backoff_flag(store, "infra_backoff:llm")
                self.assertIsNotNone(glob)
                assert glob is not None
                self.assertEqual(glob["kind"], "auth_expired")
                clear_backoff_flag(store, "infra_backoff:llm")
            finally:
                store.close()

    def test_base_drift_requeues_stage_retries_to_max_and_triage_obsolete(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/app.py": "X = 1\n",
                    "tests/test_app.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())
                base_repo = RepoConfig(
                    alias="app",
                    path=repo,
                    base="main",
                    read_paths=("src/**", "tests/**"),
                    verify_commands=("python3 -m unittest discover -s tests",),
                )

                # 1) base branch drifted during publish -> deferred_infra (requeues cleanly, preserves checkpoint)
                prof_drift = ProjectProfile(
                    id="p-fix",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={"app": base_repo},
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                )

                class _EditOkRouter(ModelRouter):
                    def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nClean."}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        (agentic.workspace_dir / "app/src/app.py").write_text("X = 9\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Set X=9"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng_d = WorkflowEngine(
                    router=_EditOkRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                with patch.object(
                    eng_d,
                    "_publish_and_open_prs",
                    side_effect=ValueError("repo app: base branch drifted from aaa111 to bbb222"),
                ):
                    out_d = eng_d.execute(
                        prof_drift,
                        Task(board_id="b1", key="DRF-1", version=1, title="Drift test", description="Fix", status="TO DO"),
                    )
                self.assertEqual(out_d.status, "deferred_infra")
                self.assertIn("базовая ветка обновилась", out_d.summary.lower())
                self.assertIsNotNone(store.get_flag("checkpoint:p-fix:DRF-1"))

                # 2) stage_verify fails on attempts 1 and 2, succeeds on attempt 3 (no early cutoff at stage_failures < 2)
                stage_cmd = (
                    'python3 -c \'import json,sys; d=json.load(sys.stdin); '
                    'ok = ("X = 33" in d.get("unified_diff", "")); '
                    'print(json.dumps({"ok": ok, "summary": "ok" if ok else "expected X=33"})); '
                    'sys.exit(0 if ok else 1)\''
                )
                prof_stg = ProjectProfile(
                    id="p-fix",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={"app": base_repo},
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                    autonomy=AutonomyPolicy(auto_merge="off", stage_verify_cmd=stage_cmd, stage_verify_timeout_s=15),
                )
                stg_edits = {"n": 0}

                class _ThirdTimeCharmRouter(ModelRouter):
                    def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nClean."}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        stg_edits["n"] += 1
                        val = "33" if stg_edits["n"] >= 3 else str(stg_edits["n"] + 10)
                        (agentic.workspace_dir / "app/src/app.py").write_text(f"X = {val}\n", encoding="utf-8")
                        return ProviderResult(reply={"text": f"Set X={val}"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng_s = WorkflowEngine(
                    router=_ThirdTimeCharmRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_s = eng_s.execute(
                    prof_stg,
                    Task(board_id="b1", key="STG-3", version=1, title="Need 33", description="Fix", status="TO DO"),
                )
                self.assertEqual(out_s.status, "published")
                self.assertEqual(out_s.attempts, 3)

                # 3) TICKET_ACTION: obsolete closes non-code remark cleanly as obsolete/done
                class _ObsoleteRouter(ModelRouter):
                    def invoke(self, **_kw):
                        reply = (
                            "TICKET_TITLE: Примечание из чата\n"
                            "TICKET_TYPE: Task\n"
                            "TICKET_ACTION: obsolete\n"
                            "TICKET_SUMMARY: Это случайная реплика из треда, дефекта в коде нет.\n"
                        )
                        return ProviderResult(reply={"text": reply}, metadata={}, input_tokens=15, output_tokens=10), 0.01

                eng_o = WorkflowEngine(
                    router=_ObsoleteRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_o = eng_o.execute(
                    prof_drift,
                    Task(board_id="b1", key="OBS-1", version=1, title="Не забыть сместить дату", description="Чат", status="TO DO"),
                )
                self.assertEqual(out_o.status, "obsolete")
                it_obs = store.get_internal_task("b1", "OBS-1")
                assert it_obs is not None
                self.assertEqual(it_obs["stage"], "done")

                # 4) PartialAgenticEditError caused by transient LLM failure (codex/agy quota) defers as deferred_infra
                from autofixer.core.resilience import clear_backoff_flag, read_backoff_flag
                from autofixer.workflows.stages import PartialAgenticEditError

                partial_calls = {"n": 0}

                class _PartialOutageRouter(ModelRouter):
                    def invoke(self, *, agentic=None, **_kw):
                        partial_calls["n"] += 1
                        assert agentic is not None
                        (agentic.workspace_dir / "app/src/app.py").write_text("X = 77\n", encoding="utf-8")
                        raise OSError("codex did not return a valid result")

                eng_p = WorkflowEngine(
                    router=_PartialOutageRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_p = eng_p.execute(
                    prof_drift,
                    Task(board_id="b1", key="PRT-1", version=1, title="Partial outage", description="Fix", status="TO DO"),
                )
                self.assertEqual(out_p.status, "deferred_infra")
                self.assertEqual(out_p.attempts, 1)
                self.assertEqual(partial_calls["n"], 1)
                self.assertIsNotNone(store.get_flag("checkpoint:p-fix:PRT-1"))
                self.assertIsNotNone(read_backoff_flag(store, "infra_backoff:llm"))
                clear_backoff_flag(store, "infra_backoff:llm")
                del PartialAgenticEditError
            finally:
                store.close()

    def test_ui_stage_verify_path_gating_feedback_loop_and_auth_deferral(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "web"
            _init_repo(
                repo,
                {
                    "src/calc.py": "X = 1\n",
                    "views/form.html": "<div>v1</div>\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            log_file = root / "ui_hook_calls.jsonl"
            mode_file = root / "ui_hook_mode.txt"
            ui_hook_script = root / "ui_hook.py"
            ui_hook_script.write_text(
                "import json, os, pathlib, sys\n"
                "payload = json.load(sys.stdin)\n"
                f"log_p = pathlib.Path({str(log_file)!r})\n"
                "with log_p.open('a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(payload, ensure_ascii=False) + '\\n')\n"
                f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
                "sdir = pathlib.Path(payload.get('screenshots_dir') or '')\n"
                "if mode == 'auth_expired':\n"
                "    print(json.dumps({'ok': False, 'auth_expired': True, 'summary': 'session cookie expired'}))\n"
                "    sys.exit(1)\n"
                "if mode == 'infra_error':\n"
                "    print(json.dumps({'ok': False, 'infra_error': True, 'summary': 'chrome crashed'}))\n"
                "    sys.exit(1)\n"
                "if mode == 'skipped':\n"
                "    print(json.dumps({'ok': True, 'skipped': True, 'summary': 'staging diverged'}))\n"
                "    sys.exit(0)\n"
                "if 'v3' in payload.get('unified_diff', ''):\n"
                "    if sdir:\n"
                "        sdir.mkdir(parents=True, exist_ok=True)\n"
                "        (sdir / 'pass_form.png').write_bytes(b'\\x89PNG\\r\\n\\x1a\\nok')\n"
                "    print(json.dumps({'ok': True, 'summary': 'form renders cleanly', 'screenshots': ['pass_form.png', '../escape.png']}))\n"
                "    sys.exit(0)\n"
                "if sdir:\n"
                "    sdir.mkdir(parents=True, exist_ok=True)\n"
                "    (sdir / 'fail_form.png').write_bytes(b'\\x89PNG\\r\\n\\x1a\\nfail')\n"
                "print(json.dumps({'ok': False, 'summary': 'missing v3 button', 'details': 'Console error: v3 not found', 'screenshots': ['fail_form.png']}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            ui_cmd = f"python3 {ui_hook_script}"
            base_repo = RepoConfig(
                alias="web",
                path=repo,
                base="main",
                read_paths=("src/**", "views/**", "tests/**"),
                verify_commands=("python3 -m unittest discover -s tests",),
            )
            catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                profile = ProjectProfile(
                    id="p-ui",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={"web": base_repo},
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=3),
                    autonomy=AutonomyPolicy(
                        auto_merge="off",
                        ui_path_patterns=("views/**", "web/views/**"),
                        ui_stage_verify_cmd=ui_cmd,
                        ui_verify_timeout_s=20,
                    ),
                )

                # (a) Backend-only patch -> ui_stage_verify_cmd MUST NOT run
                mode_file.write_text("check", encoding="utf-8")

                class _BackendRouter(ModelRouter):
                    def invoke(self, *, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nOK"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        (agentic.workspace_dir / "web/src/calc.py").write_text("X = 2\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Set X=2"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng = WorkflowEngine(
                    router=_BackendRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_be = eng.execute(
                    profile,
                    Task(board_id="b1", key="UI-BE", version=1, title="Backend tweak", description="Calc fix", status="TO DO"),
                )
                self.assertEqual(out_be.status, "published")
                self.assertFalse(log_file.exists())

                # (b, c, d) UI patch fails attempt 1 (genuine UI failure), fixes to v3 on attempt 2 -> confirmed & published
                attempts_seen = {"n": 0}
                prompts_seen: list[str] = []

                class _UiFixRouter(ModelRouter):
                    def invoke(self, *, prompt="", agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nOK"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        attempts_seen["n"] += 1
                        prompts_seen.append(prompt)
                        body = "<div>v3</div>\n" if attempts_seen["n"] >= 2 else "<div>v2</div>\n"
                        (agentic.workspace_dir / "web/views/form.html").write_text(body, encoding="utf-8")
                        return ProviderResult(reply={"text": f"Updated form attempt {attempts_seen['n']}"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng_ui = WorkflowEngine(
                    router=_UiFixRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out_ui = eng_ui.execute(
                    profile,
                    Task(board_id="b1", key="UI-1", version=1, title="Fix form", description="Render v3 button", status="TO DO"),
                )
                self.assertEqual(out_ui.status, "published")
                self.assertEqual(out_ui.attempts, 2)
                calls = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[0]["ui_files"], ["web/views/form.html"])
                self.assertEqual(calls[0]["task_title"], "Fix form")
                self.assertIn("Render v3 button", calls[0]["task_description"])
                self.assertTrue(calls[0]["screenshots_dir"])
                self.assertIn("missing v3 button", prompts_seen[1])
                ui_evs = [ev for ev in store.list_events(run_id=out_ui.run_id, limit=50) if ev["stage"] == "ui_stage_verify"]
                self.assertEqual(len(ui_evs), 2)
                states = {ev["state"] for ev in ui_evs}
                self.assertEqual(states, {"rejected", "confirmed"})
                confirmed_ev = next(ev for ev in ui_evs if ev["state"] == "confirmed")
                self.assertEqual(confirmed_ev["details"]["screenshots"], ["pass_form.png"])

                # (c2) skipped=True emits state='info' and still publishes
                mode_file.write_text("skipped", encoding="utf-8")
                out_skip = eng_ui.execute(
                    profile,
                    Task(board_id="b1", key="UI-SKIP", version=1, title="Form skip", description="Skip check", status="TO DO"),
                )
                self.assertEqual(out_skip.status, "published")
                skip_evs = [ev for ev in store.list_events(run_id=out_skip.run_id, limit=50) if ev["stage"] == "ui_stage_verify"]
                self.assertEqual(len(skip_evs), 1)
                self.assertEqual(skip_evs[0]["state"], "info")
                self.assertTrue(skip_evs[0]["details"]["skipped"])

                # (e1) auth_expired=True -> deferred_infra + checkpoint preserved + outage_alert:ui_auth:p-ui set
                mode_file.write_text("auth_expired", encoding="utf-8")
                out_auth = eng_ui.execute(
                    profile,
                    Task(board_id="b1", key="UI-AUTH", version=1, title="Auth test", description="UI fix", status="TO DO"),
                )
                self.assertEqual(out_auth.status, "deferred_infra")
                self.assertIsNotNone(store.get_flag("checkpoint:p-ui:UI-AUTH"))
                self.assertIsNotNone(store.get_flag("outage_alert:ui_auth:p-ui"))
                auth_evs = [ev for ev in store.list_events(run_id=out_auth.run_id, limit=50) if ev["stage"] == "ui_stage_verify"]
                self.assertTrue(any(ev["state"] == "deferred" and ev["details"].get("auth_expired") for ev in auth_evs))

                # (e2) infra_error=True -> deferred_infra without setting outage_alert:ui_auth
                store.delete_flag("outage_alert:ui_auth:p-ui")
                mode_file.write_text("infra_error", encoding="utf-8")
                out_inf = eng_ui.execute(
                    profile,
                    Task(board_id="b1", key="UI-INF", version=1, title="Infra test", description="UI fix", status="TO DO"),
                )
                self.assertEqual(out_inf.status, "deferred_infra")
                self.assertIsNotNone(store.get_flag("checkpoint:p-ui:UI-INF"))
                self.assertIsNone(store.get_flag("outage_alert:ui_auth:p-ui"))
            finally:
                store.close()

    def test_stale_checkpoint_discarded_when_base_branch_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            _init_repo(
                repo,
                {
                    "src/app.py": "BASE = 1\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            base_repo = RepoConfig(
                alias="app",
                path=repo,
                base="main",
                read_paths=("src/**", "tests/**"),
                verify_commands=("python3 -m unittest discover -s tests",),
            )
            catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                profile = ProjectProfile(
                    id="p-cp",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={"app": base_repo},
                    models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=2),
                    autonomy=AutonomyPolicy(auto_merge="off"),
                )

                # Run 1: worker edits src/app.py then hits transient LLM error -> saves checkpoint on commit A
                class _OutageRun1(ModelRouter):
                    def invoke(self, *, agentic=None, **_kw):
                        assert agentic is not None
                        (agentic.workspace_dir / "app/src/app.py").write_text("BASE = 1\nFIX_OLD = True\n", encoding="utf-8")
                        raise OSError("agy exited with status 3: upgrade your subscription")

                eng1 = WorkflowEngine(
                    router=_OutageRun1(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out1 = eng1.execute(
                    profile,
                    Task(board_id="b1", key="CP-1", version=1, title="Checkpoint test", description="Fix", status="TO DO"),
                )
                self.assertEqual(out1.status, "deferred_infra")
                self.assertIsNotNone(store.get_flag("checkpoint:p-cp:CP-1"))

                # Clear LLM backoff; first verify same-base run DOES preserve checkpoint
                from autofixer.core.resilience import clear_backoff_flag
                clear_backoff_flag(store, "infra_backoff:llm")
                clear_backoff_flag(store, "infra_backoff:p-cp:CP-1")

                seen_same_base: list[str] = []

                class _SameBaseInspect(ModelRouter):
                    def invoke(self, *, agentic=None, **_kw):
                        assert agentic is not None
                        seen_same_base.append((agentic.workspace_dir / "app/src/app.py").read_text(encoding="utf-8"))
                        raise OSError("agy exited with status 3: upgrade your subscription")

                eng_same = WorkflowEngine(
                    router=_SameBaseInspect(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                eng_same.execute(
                    profile,
                    Task(board_id="b1", key="CP-1", version=1, title="Checkpoint test", description="Fix", status="TO DO"),
                )
                self.assertIn("FIX_OLD = True", seen_same_base[0])

                # Now main advances with a new merged PR commit B!
                (repo / "src/app.py").write_text("BASE = 1\nNEW_MASTER_FEATURE = True\n", encoding="utf-8")
                git_run(repo, "add", "-A")
                git_run(repo, "commit", "-m", "new master feature")

                clear_backoff_flag(store, "infra_backoff:llm")
                clear_backoff_flag(store, "infra_backoff:p-cp:CP-1")

                seen_new_base: list[str] = []

                class _NewBaseInspect(ModelRouter):
                    def invoke(self, *, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nOK"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        cur = (agentic.workspace_dir / "app/src/app.py").read_text(encoding="utf-8")
                        seen_new_base.append(cur)
                        (agentic.workspace_dir / "app/src/app.py").write_text(cur + "FIX_CLEAN = True\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Applied fix cleanly on top of new master"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng2 = WorkflowEngine(
                    router=_NewBaseInspect(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out2 = eng2.execute(
                    profile,
                    Task(board_id="b1", key="CP-1", version=1, title="Checkpoint test", description="Fix", status="TO DO"),
                )
                self.assertEqual(out2.status, "published")
                self.assertIn("NEW_MASTER_FEATURE = True", seen_new_base[0])
                self.assertNotIn("FIX_OLD = True", seen_new_base[0])
            finally:
                store.close()

    def test_multi_repo_conflict_resolution_handles_edits_in_non_conflicting_sibling_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web_repo = root / "web"
            node_repo = root / "node3"
            _init_repo(
                web_repo,
                {
                    "src/task.py": "VAL = 1\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            _init_repo(
                node_repo,
                {
                    "src/worker.py": "VER = 1\n",
                    "tests/test_ok.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            profile = ProjectProfile(
                id="p-mr",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "web": RepoConfig(
                        alias="web",
                        path=web_repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                    "node3": RepoConfig(
                        alias="node3",
                        path=node_repo,
                        base="main",
                        read_paths=("src/**", "tests/**"),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                },
                models=ModelPolicy(worker="w1", reviewer="w1", fast="w1", max_attempts=2),
                autonomy=AutonomyPolicy(auto_merge="off"),
            )
            # Publish initial multi-repo branch touching BOTH web and node3
            with open_multi_repo_workspace(profile, "MR-1", 1) as ws1:
                p1 = apply_edits(
                    profile,
                    ws1.files_by_repo(),
                    [
                        FileEdit("web", "src/task.py", "VAL = 1", "VAL = 2"),
                        FileEdit("node3", "src/worker.py", "VER = 1", "VER = 2"),
                    ],
                )
                pub1 = publish_multi_repo(profile, ws1.bases, p1, "MR-1", 1)

            # Advance ONLY web main to create a conflict in web, while node3 stays conflict-free!
            (web_repo / "src/task.py").write_text("VAL = 99\n", encoding="utf-8")
            git_run(web_repo, "add", "-A")
            git_run(web_repo, "commit", "-m", "conflicting web change")

            catalog = ModelCatalog(tiers={"w1": TierSpec("w1", "fake", "m-w")}, network=NetworkConfig())
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                store.upsert_run(
                    run_id="r-prev",
                    project_id="p-mr",
                    board_id="b1",
                    task_key="MR-1",
                    task_version=1,
                    status="pr_conflict",
                    branch=pub1.branch,
                    repos=pub1.commits,
                    pr_urls={"web": "https://example.org/web/pr/1", "node3": "https://example.org/node3/pr/1"},
                )
                store.set_flag("supervisor:crash_requeue:p-mr:MR-1:1", "2")
                store.set_flag("supervisor:crash_escalated:p-mr:MR-1:1", "1")

                class _ConflictEditBothRouter(ModelRouter):
                    def invoke(self, *, agentic=None, stage="", **_kw):
                        if stage == "review":
                            return ProviderResult(reply={"text": "APPROVE\nClean"}, metadata={}, input_tokens=10, output_tokens=5), 0.01
                        assert agentic is not None
                        (agentic.workspace_dir / "web/src/task.py").write_text("VAL = 101\n", encoding="utf-8")
                        (agentic.workspace_dir / "node3/src/worker.py").write_text("VER = 3\n", encoding="utf-8")
                        return ProviderResult(reply={"text": "Resolved web conflict and adjusted node3"}, metadata={}, input_tokens=20, output_tokens=10), 0.01

                eng = WorkflowEngine(
                    router=_ConflictEditBothRouter(catalog, lambda t: FakeProvider(lambda p, s: {}, model=t.model), budgets=budgets),
                    runner=LocalSandboxRunner(),
                    store=store,
                    journal=journal,
                    budgets=budgets,
                )
                out = eng.execute(
                    profile,
                    Task(board_id="b1", key="MR-1", version=1, title="Multi-repo conflict", description="Fix", status="TO DO"),
                )
                self.assertEqual(out.status, "published")
                self.assertIn("web", out.commits)
                self.assertIn("node3", out.commits)
                self.assertIsNone(store.get_flag("supervisor:crash_requeue:p-mr:MR-1:1"))
                self.assertIsNone(store.get_flag("supervisor:crash_escalated:p-mr:MR-1:1"))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
