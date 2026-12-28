import json
from pathlib import Path
import tempfile
import unittest

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import AutonomyPolicy, ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider, RejectedReply
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.messengers.channels import ChannelMatcher, ChatChannelRule
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.runners.base import LocalSandboxRunner
from autofixer.triage.classifier import TaskClassifier
from autofixer.triage.formalizer import TicketFormalizer
from autofixer.vcs.workspace import git_run
from autofixer.workflows.engine import WorkflowEngine
from autofixer.workflows.explorer import RepoExplorer


def _init_repo(path: Path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", "main")
    for rel, body in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")


class TestTriageExplorerAndWorkflows(unittest.TestCase):
    def _catalog(self) -> ModelCatalog:
        return ModelCatalog(
            network=NetworkConfig(),
            tiers={
                "fast": TierSpec("fast", "fake", "m-fast"),
                "mid": TierSpec("mid", "fake", "m-mid"),
                "strong": TierSpec("strong", "fake", "m-strong"),
                "rev": TierSpec("rev", "fake", "m-rev"),
            },
        )

    def test_classifier_routes_shared_board_and_pauses_when_ambiguous(self):
        p_bill = ProjectProfile(
            id="billing",
            tracker=TrackerConfig(board_id="shared", type="memory", shared_board=True),
            repos={"api": RepoConfig("api", Path("/tmp/a"), edit_paths=("src/**",))},
            models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", triage="fast"),
        )
        p_auth = ProjectProfile(
            id="auth",
            tracker=TrackerConfig(board_id="shared", type="memory", shared_board=True),
            repos={"api": RepoConfig("api", Path("/tmp/b"), edit_paths=("src/**",))},
            models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", triage="fast"),
        )

        def make_router(conf: float, proj: str, wtype: str = "bug"):
            def factory(tier):
                def handle(prompt, schema):
                    ctx = json.loads(prompt.split("\nDATA\n", 1)[1])["context"]
                    return {
                        "context": ctx,
                        "project_id": proj,
                        "work_type": wtype,
                        "complexity": "low",
                        "confidence": conf,
                        "rationale": "matched keywords",
                    }
                return FakeProvider(handle)
            return ModelRouter(self._catalog(), factory)

        task = Task(board_id="shared", key="SH-1", version=1, title="Invoice rounding", description="fix cents", status="TO DO")
        dec_ok = TaskClassifier(make_router(0.92, "billing")).classify(task, [p_bill, p_auth], run_id="r1")
        self.assertEqual(dec_ok.project_id, "billing")
        self.assertFalse(dec_ok.needs_confirmation)

        dec_amb = TaskClassifier(make_router(0.45, "billing")).classify(task, [p_bill, p_auth], run_id="r2")
        self.assertTrue(dec_amb.needs_confirmation)

    def test_large_repo_explorer_and_feature_hitl_approval_and_research(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create >12 files to trigger large-repo explorer
            repo_files = {f"src/mod_{i}.py": f"VAL_{i} = {i}\n" for i in range(15)}
            repo_files["AGENTS.md"] = "# Rules\nKeep changes minimal.\n"
            repo_files["tests/test_ok.py"] = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            _init_repo(root / "repo", repo_files)

            profile = ProjectProfile(
                id="big",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=root / "repo",
                        base="main",
                        read_paths=("src/**", "AGENTS.md"),
                        edit_paths=("src/**/*.py",),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    )
                },
                autonomy=AutonomyPolicy(approve_features=True, skip_intermediate_approvals=False),
                models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", triage="fast"),
            )

            def factory(tier):
                def handle(prompt, schema):
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    ctx = data["context"]
                    if "requested_paths" in schema["properties"]:
                        return {"context": ctx, "requested_paths": ["app/src/mod_0.py", "app/AGENTS.md"]}
                    if "approved" in schema["properties"]:
                        return {"context": ctx, "approved": True, "summary": "lgtm", "findings": []}
                    if "title" in schema["properties"] and "work_type" in schema["properties"]:
                        return {"context": ctx, "title": "Feature X", "description": "Add X", "work_type": "feature", "labels": ["autofix"]}
                    stage = data["stage"]
                    if stage == "analysis":
                        return {"context": ctx, "cause": "need feature", "locations": ["app/src/mod_0.py"]}
                    if stage == "plan":
                        return {"context": ctx, "plan": "update VAL_0 to 100", "paths": ["app/src/mod_0.py"]}
                    if stage == "edit":
                        return {"context": ctx, "edits": [{"repo": "app", "path": "src/mod_0.py", "old": "VAL_0 = 0", "new": "VAL_0 = 100"}]}
                    raise AssertionError(stage)
                return FakeProvider(handle, model=tier.model)

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                budgets = BudgetManager(store)
                router = ModelRouter(self._catalog(), factory, budgets=budgets)
                explorer = RepoExplorer(router, max_files=5, inline_threshold_files=5)
                engine = WorkflowEngine(
                    router=router, runner=LocalSandboxRunner(), store=store, journal=journal, budgets=budgets, explorer=explorer
                )
                # 1. Feature pauses for approval
                ftask = Task(board_id="b1", key="BIG-1", version=1, title="Add feature", description="Set VAL_0=100", status="IN PROGRESS")
                paused = engine.execute(profile, ftask, work_type="feature", complexity="low")
                self.assertEqual(paused.status, "awaiting_approval")
                self.assertTrue(paused.approval_id)

                # 2. Resume after approval -> publishes branch
                ap = store.get_approval(paused.approval_id)
                published = engine.execute(profile, ftask, work_type="feature", complexity="low", approved_plan=ap["payload"])
                self.assertEqual(published.status, "published")
                self.assertEqual(published.branch, "repair/big-1-v1")

                # 3. Research produces report without creating a branch
                rtask = Task(board_id="b1", key="BIG-2", version=1, title="Explain mod_0", description="How does it work?", status="IN PROGRESS")
                res = engine.execute(profile, rtask, work_type="research", complexity="low")
                self.assertEqual(res.status, "report_ready")
                self.assertEqual(res.branch, "")

                # 4. Formalizer creates sanitized draft ticket
                draft = TicketFormalizer(router).from_message(profile, "Please add X, token=secret123", run_id="r-form")
                self.assertEqual(draft.title, "Feature X")
                self.assertNotIn("secret123", draft.description)
            finally:
                store.close()

    def test_triage_cascade_escalates_uncertain_and_failed_parses(self):
        policy = ModelPolicy(
            low="fast",
            medium="mid",
            high="strong",
            reviewer="rev",
            triage="fast",
            triage_escalation=("mid", "strong"),
        )
        p_bill = ProjectProfile(
            id="billing",
            tracker=TrackerConfig(board_id="shared", type="memory", shared_board=True),
            repos={"api": RepoConfig("api", Path("/tmp/a"), edit_paths=("src/**",))},
            models=policy,
        )
        p_auth = ProjectProfile(
            id="auth",
            tracker=TrackerConfig(board_id="shared", type="memory", shared_board=True),
            repos={"api": RepoConfig("api", Path("/tmp/b"), edit_paths=("src/**",))},
            models=policy,
        )

        called: list[str] = []

        def factory(tier: TierSpec):
            def handle(prompt: str, schema: dict):
                called.append(tier.name)
                ctx = json.loads(prompt.split("\nDATA\n", 1)[1])["context"]
                if "project_id" in schema["properties"]:
                    if tier.name == "fast":
                        return {
                            "context": ctx,
                            "project_id": "billing",
                            "work_type": "bug",
                            "complexity": "low",
                            "confidence": 0.42,
                            "rationale": "unsure",
                        }
                    if tier.name == "mid":
                        raise RejectedReply({"tier": "mid"}, "malformed reply")
                    return {
                        "context": ctx,
                        "project_id": "auth",
                        "work_type": "bug",
                        "complexity": "medium",
                        "confidence": 0.91,
                        "rationale": "oauth token path",
                    }
                if "relevant" in schema["properties"]:
                    msg = json.loads(prompt.split("\nDATA\n", 1)[1])["message"]
                    if "спасибо" in msg:
                        return {"context": ctx, "relevant": False, "confidence": 0.95, "reason": "chatter"}
                    if tier.name == "fast":
                        return {"context": ctx, "relevant": False, "confidence": 0.55, "reason": "borderline"}
                    return {"context": ctx, "relevant": True, "confidence": 0.88, "reason": "real bug"}
                raise AssertionError(schema)

            return FakeProvider(handle, model=tier.model)

        router = ModelRouter(self._catalog(), factory)

        # 1. TaskClassifier: fast (low confidence) -> mid (RejectedReply) -> strong (confident match)
        task = Task(board_id="shared", key="SH-9", version=1, title="Token refresh fails", description="401 on refresh", status="TO DO")
        dec = TaskClassifier(router).classify(task, [p_bill, p_auth], run_id="r-cas")
        self.assertEqual(called, ["fast", "mid", "strong"])
        self.assertEqual(dec.project_id, "auth")
        self.assertFalse(dec.needs_confirmation)

        # 2. ChannelMessageFilter: clear noise stops at fast; borderline escalates to mid
        rule = ChatChannelRule(
            id="ch1",
            chat_id="-100",
            project_id="auth",
            filter_mode="llm",
            topic_description="Auth bugs",
            confidence_threshold=0.75,
        )
        filt = ChannelMatcher([rule], router=router, profiles={"auth": p_auth})

        called.clear()
        noise = filt.match_chat("-100", "спасибо, всё понятно, хорошего дня", run_id="r-ch1")
        self.assertFalse(noise.matched)
        self.assertEqual(called, ["fast"])

        called.clear()
        borderline = filt.match_chat("-100", "у кого-то еще отваливается вход через токен?", run_id="r-ch2")
        self.assertTrue(borderline.matched)
        self.assertEqual(called, ["fast", "mid"])

    def test_classify_intake_distinguishes_ticket_idea_ambiguous_and_rejects_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root / "billing-repo", {"README.md": "# Billing Service\nHandles invoices and VAT."})
            _init_repo(root / "auth-repo", {"README.md": "# Auth Service\nOAuth login and sessions."})
            p_bill = ProjectProfile(
                id="billing",
                tracker=TrackerConfig(board_id="b-bill", type="memory", labels=("billing",)),
                repos={"api": RepoConfig("api", root / "billing-repo", edit_paths=("src/**",))},
                autonomy=AutonomyPolicy(approve_features=True, skip_intermediate_approvals=False),
                models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", triage="fast"),
            )
            p_auth = ProjectProfile(
                id="auth",
                tracker=TrackerConfig(board_id="b-auth", type="memory", labels=("auth",)),
                repos={"api": RepoConfig("api", root / "auth-repo", edit_paths=("src/**",))},
                autonomy=AutonomyPolicy(approve_features=True, skip_intermediate_approvals=False),
                models=ModelPolicy(low="fast", medium="mid", high="strong", reviewer="rev", triage="fast"),
            )
            seen_payloads: list[dict] = []

            def make_router(intent: str, proj: str, conf: float, wtype: str = "bug"):
                def factory(tier):
                    def handle(prompt, schema):
                        data = json.loads(prompt.split("\nDATA\n", 1)[1])
                        seen_payloads.append(data)
                        return {
                            "context": data["context"],
                            "intent": intent,
                            "project_id": proj,
                            "work_type": wtype,
                            "complexity": "low",
                            "confidence": conf,
                            "rationale": "matched readme",
                        }
                    return FakeProvider(handle)
                return ModelRouter(self._catalog(), factory)

            # 1. Confident ticket routes to billing and passes sanitized README snippet
            dec_ticket = TaskClassifier(make_router("ticket", "billing", 0.91)).classify_intake(
                "VAT rounding bug in invoice PDF", [p_bill, p_auth], run_id="r-t1"
            )
            self.assertFalse(dec_ticket.ambiguous)
            self.assertEqual(dec_ticket.intent, "ticket")
            self.assertEqual(dec_ticket.project_id, "billing")
            self.assertIn("Handles invoices and VAT", seen_payloads[0]["projects"][0]["repo_details"][0]["summary"])

            # 2. Confident idea stays non-ambiguous with intent='idea'
            dec_idea = TaskClassifier(make_router("idea", "", 0.88, "feature")).classify_intake(
                "Maybe someday add dark theme toggle", [p_bill, p_auth], run_id="r-t2", auto_intent=True
            )
            self.assertFalse(dec_idea.ambiguous)
            self.assertEqual(dec_idea.intent, "idea")

            # 3. Low confidence marks ambiguous
            dec_amb = TaskClassifier(make_router("ticket", "auth", 0.42)).classify_intake(
                "Something feels slow", [p_bill, p_auth], run_id="r-t3"
            )
            self.assertTrue(dec_amb.ambiguous)

            # 4. Raw secret is rejected before any model call
            seen_before = len(seen_payloads)
            with self.assertRaises(ValueError):
                TaskClassifier(make_router("ticket", "auth", 0.99)).classify_intake(
                    "Authorization: Bearer sk-1234567890abcdef12345", [p_bill, p_auth], run_id="r-t4"
                )
            self.assertEqual(len(seen_payloads), seen_before)


if __name__ == "__main__":
    unittest.main()
