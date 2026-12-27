from pathlib import Path
import tempfile
import unittest

from autofixer.core.budgets import BudgetExceeded, BudgetManager
from autofixer.core.models import BudgetPolicy, ModelPolicy
from autofixer.llm.executor import AuthorExecutor, NetworkConfig, VpnPreflightError
from autofixer.llm.providers import AgyProvider, FakeProvider, RejectedReply, _matches_no_proxy
from autofixer.llm.router import ModelCatalog, ModelRouter
from autofixer.llm.store import ProposalStore
from autofixer.observability.store import StateStore


class TestLlmRouterAndVpn(unittest.TestCase):
    def test_catalog_loads_example_and_escalates_tiers_with_separate_reviewer(self):
        root = Path(__file__).resolve().parents[2]
        catalog = ModelCatalog.load(root / "examples/models.toml")
        policy = ModelPolicy(low="fast-default", medium="balanced-default", high="strong-default", reviewer="strong-reviewer", escalation=True)
        seen_models: list[str] = []

        def factory(tier):
            seen_models.append(tier.model)
            return FakeProvider(lambda p, s: {"ok": True}, model=tier.model, input_tokens=200, output_tokens=100)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                budgets = BudgetManager(store)
                router = ModelRouter(catalog, factory, budgets=budgets)
                t1 = router.select_executor_tier(policy, "low", attempt=1)
                t2 = router.select_executor_tier(policy, "low", attempt=2)
                t3 = router.select_executor_tier(policy, "low", attempt=3)
                rev = router.select_reviewer_tier(policy)

                self.assertEqual(t1.name, "fast-default")
                self.assertEqual(t2.name, "balanced-default")
                self.assertEqual(t3.name, "strong-default")
                self.assertEqual(rev.name, "strong-reviewer")
                self.assertNotEqual(t1.model, rev.model)

                schema = {"type": "object", "required": ["ok"], "additionalProperties": False, "properties": {"ok": {"type": "boolean"}}}
                res, cost = router.invoke(
                    project_id="demo",
                    run_id="r1",
                    tier=t1,
                    budget_policy=BudgetPolicy(max_tokens_per_task=400),
                    prompt="fix",
                    schema=schema,
                )
                self.assertTrue(res.reply["ok"])
                self.assertGreater(cost, 0.0)

                # Next call exceeds task budget (300 already spent, check + spend)
                router.invoke(
                    project_id="demo",
                    run_id="r1",
                    tier=t1,
                    budget_policy=BudgetPolicy(max_tokens_per_task=1000),
                    prompt="fix2",
                    schema=schema,
                )
                with self.assertRaises(BudgetExceeded):
                    router.invoke(
                        project_id="demo",
                        run_id="r1",
                        tier=t1,
                        budget_policy=BudgetPolicy(max_tokens_per_task=500),
                        prompt="fix3",
                        schema=schema,
                    )
            finally:
                store.close()

    def test_proposal_store_caches_reply_and_rejects_tool_calls(self):
        schema = {"type": "object", "required": ["x"], "additionalProperties": False, "properties": {"x": {"type": "string"}}}
        with tempfile.TemporaryDirectory() as tmp:
            p = FakeProvider(lambda prompt, s: {"x": "ok"})
            ps = ProposalStore(Path(tmp) / "p1", lambda text: p.structured(text, schema))
            r1 = ps.obtain("hello", 1)
            r2 = ps.obtain("hello", 1)
            self.assertEqual(r1.reply, r2.reply)
            self.assertEqual(len(p.calls), 1)

            bad = FakeProvider(lambda prompt, s: {"__tool_call__": True})
            ps_bad = ProposalStore(Path(tmp) / "p2", lambda text: bad.structured(text, schema))
            with self.assertRaises(RejectedReply):
                ps_bad.obtain("bad", 1)

    def test_vpn_preflight_fails_closed_and_builds_sidecar_command(self):
        ex_direct_req = AuthorExecutor(NetworkConfig(mode="direct", require_vpn=True))
        with self.assertRaises(VpnPreflightError):
            ex_direct_req.preflight()

        ex_proxy_fail = AuthorExecutor(
            NetworkConfig(mode="proxy", require_vpn=True, proxy_url="http://host.docker.internal:7890"),
            probe_fn=lambda net: False,
        )
        with self.assertRaises(VpnPreflightError):
            ex_proxy_fail.preflight()

        ex_proxy_ok = AuthorExecutor(
            NetworkConfig(mode="proxy", require_vpn=True, proxy_url="http://host.docker.internal:7890"),
            probe_fn=lambda net: True,
        )
        ex_proxy_ok.preflight()
        cmd, env = ex_proxy_ok.build_compose_command()
        self.assertIn("docker/author.compose.yaml", cmd)
        author_yaml = (Path(__file__).resolve().parents[2] / "docker/author.compose.yaml").read_text(encoding="utf-8")
        self.assertIn("host.docker.internal:host-gateway", author_yaml)
        self.assertEqual(env["AUTOFIXER_HTTPS_PROXY"], "http://host.docker.internal:7890")

        ex_sidecar = AuthorExecutor(
            NetworkConfig(mode="vpn_sidecar", require_vpn=True),
            probe_fn=lambda net: True,
        )
        scmd, _ = ex_sidecar.build_compose_command()
        self.assertIn("docker/vpn.compose.yaml", scmd)
        self.assertIn("autofixer-author-vpn", scmd)

        import os
        old_np = os.environ.get("NO_PROXY")
        try:
            os.environ["NO_PROXY"] = "localhost,127.0.0.1,api.deepseek.com"
            self.assertTrue(_matches_no_proxy("https://api.deepseek.com/v1/chat/completions"))
            self.assertFalse(_matches_no_proxy("https://api.openai.com/v1/models"))
        finally:
            if old_np is None:
                os.environ.pop("NO_PROXY", None)
            else:
                os.environ["NO_PROXY"] = old_np

    def test_agy_provider_parses_stream_json_and_rejects_disallowed_tool_steps(self):
        import json
        import subprocess

        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
        }
        good_stream = "\n".join(
            [
                json.dumps({"event": "init", "init": {"permission_mode": "strict"}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE"}}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "status": "SUCCESS",
                            "structured_output": {"ok": True},
                            "usage": {"input_tokens": 120, "output_tokens": 15},
                        },
                    }
                ),
            ]
        )
        seen_calls = []

        def fake_run(cmd, **kw):
            seen_calls.append((cmd, kw.get("input", "")))
            return subprocess.CompletedProcess(cmd, 0, stdout=good_stream, stderr="")

        p_ok = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            run_cmd=fake_run,
        )
        res = p_ok.structured("Return ok=true", schema)
        self.assertEqual(res.reply, {"ok": True})
        self.assertEqual(res.input_tokens, 120)
        self.assertEqual(res.output_tokens, 15)
        self.assertIn("--input-format", seen_calls[0][0])
        self.assertEqual(json.loads(seen_calls[0][1]), {"event": "user", "message": {"content": "Return ok=true"}})

        tool_stream = "\n".join(
            [
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"ok": True}}}),
            ]
        )
        p_bad = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=tool_stream, stderr=""),
        )
        with self.assertRaises(RejectedReply):
            p_bad.structured("Return ok=true", schema)


if __name__ == "__main__":
    unittest.main()
