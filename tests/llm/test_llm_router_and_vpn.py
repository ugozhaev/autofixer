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

    def test_agy_agentic_modes_enforce_tool_and_mcp_allowlists_and_reviewer_fallback(self):
        import json
        import subprocess
        from autofixer.core.models import (
            BudgetPolicy,
            McpServerConfig,
            ModelPolicy,
            PatchSet,
            ProjectProfile,
            RepoConfig,
            Task,
            TrackerConfig,
            VerificationResult,
        )
        from autofixer.llm.providers import FakeProvider
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
        from autofixer.vcs.patch import collect_patch_from_dir
        from autofixer.workflows.reviewer import IndependentReviewer

        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
        }
        # 1. Agentic edit mode allows read_file + allowlisted MCP tool, rejects run_command and non-allowlisted MCP tool
        ok_agentic_stream = "\n".join(
            [
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file"}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "search_web"}}),
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DENIED", "tool_name": "bash"}}),
                json.dumps({
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "call_mcp_tool",
                        "tool_info": {"parameters": {"ServerName": "srv", "ToolName": "read_only"}},
                    },
                }),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": '{"ok": true}'}}),
            ]
        )
        seen_agentic_cmds: list[list[str]] = []

        def _run_agentic(cmd, **kw):
            seen_agentic_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=ok_agentic_stream, stderr="")

        p_edit = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            agentic_mode="edit",
            workspace_dir="/workspace",
            allowed_mcp_tools=("srv/read_only",),
            run_cmd=_run_agentic,
        )
        res = p_edit.structured("Fix bug", schema)
        self.assertEqual(res.reply, {"ok": True})
        self.assertEqual(res.metadata["tools_used"], ["read_file", "search_web", "call_mcp_tool"])
        self.assertNotIn("--json-schema", seen_agentic_cmds[0])
        from autofixer.llm.providers import _extract_json_reply
        self.assertEqual(_extract_json_reply('```json\n{"ok": true}\n```'), {"ok": True})
        self.assertEqual(_extract_json_reply('Done editing.\n{"ok": true}'), {"ok": True})

        from autofixer.llm.providers import DshProvider
        dsh_stream = "\n".join(
            [
                json.dumps({"type": "tool_call", "tool": "read", "input": {"file_path": "/workspace/a.py"}}),
                json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 1000, "outputTokens": 50, "cacheReadTokens": 800}}),
                json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": '{"ok": true}'}),
            ]
        )
        dsh_ok = DshProvider(
            model="deepseek-v4-pro",
            agentic_mode="edit",
            workspace_dir="/workspace",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=dsh_stream, stderr=""),
        )
        dsh_res = dsh_ok.structured("Fix", schema)
        self.assertEqual(dsh_res.reply, {"ok": True})
        self.assertEqual(dsh_res.input_tokens, 1800)
        self.assertEqual(dsh_res.output_tokens, 50)
        bad_dsh_stream = json.dumps({"type": "tool_call", "tool": "bash", "input": {"command": "id"}})
        dsh_bad = DshProvider(
            model="deepseek-v4-pro",
            agentic_mode="edit",
            workspace_dir="/workspace",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=bad_dsh_stream, stderr=""),
        )
        with self.assertRaises(RejectedReply):
            dsh_bad.structured("Fix", schema)
        self.assertTrue(AgyProvider._is_safe_readonly_command("grep -rn vk_227 /workspace/node3 | head -n 30"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("grep -rnE '->count|=>' /workspace/web 2>/dev/null || true"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("cd /workspace/node3 && find module -name '*227*' 2>/dev/null"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("grep -rnE '(foo|bar)' \\\n  /workspace/mcp/src/tools/support.ts"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("cd /workspace/web; cat -A a.php | head -5; tr -d '\\r' < a.php | wc -l"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("ls -la /tmp/.gemini/antigravity-cli/mcp/srv/"))
        self.assertTrue(AgyProvider._is_safe_readonly_command("cat /tmp/.gemini/antigravity-cli/mcp/srv/read_tool.json"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("cat /tmp/.gemini/antigravity-cli/mcp/../secrets.json"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("ls /tmp/.gemini/other"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("curl https://example.org"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("grep a /workspace; rm -rf /workspace"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("grep a /workspace > /tmp/out"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("find /workspace -name '*.php' -exec rm {} +"))
        self.assertFalse(AgyProvider._is_safe_readonly_command("cat /run/agy-auth/token"))

        # Idle-stream timeout: active output longer than idle_timeout_s succeeds; silent hang is killed promptly.
        import os as _os
        import sys as _sys
        from autofixer.llm.providers import _run_streaming_with_idle_timeout

        with tempfile.TemporaryDirectory() as tmp:
            active = _run_streaming_with_idle_timeout(
                [_sys.executable, "-c", "import time; [print(i, flush=True) or time.sleep(0.25) for i in range(4)]"],
                cwd=tmp,
                env=dict(_os.environ),
                stdin_data="",
                idle_timeout_s=0.6,
                max_timeout_s=5.0,
            )
            self.assertEqual(active.returncode, 0)
            self.assertIn("3", active.stdout)

            with self.assertRaises(subprocess.TimeoutExpired):
                _run_streaming_with_idle_timeout(
                    [_sys.executable, "-c", "import time; time.sleep(5)"],
                    cwd=tmp,
                    env=dict(_os.environ),
                    stdin_data="",
                    idle_timeout_s=0.4,
                    max_timeout_s=5.0,
                )

        bad_mcp_stream = "\n".join(
            [
                json.dumps({
                    "event": "step_update",
                    "step_update": {
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "call_mcp_tool",
                        "tool_info": {"parameters": {"ServerName": "srv", "ToolName": "write_all"}},
                    },
                }),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"ok": True}}}),
            ]
        )
        p_bad_mcp = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            agentic_mode="edit",
            workspace_dir="/workspace",
            allowed_mcp_tools=("srv/read_only",),
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=bad_mcp_stream, stderr=""),
        )
        with self.assertRaises(RejectedReply):
            p_bad_mcp.structured("Fix bug", schema)

        # 2. Agentic review mode rejects write tools even if emitted
        review_write_stream = "\n".join(
            [
                json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "edit_file"}}),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": {"ok": True}}}),
            ]
        )
        p_rev_write = AgyProvider(
            model="claude-opus-5-5-high",
            effort="high",
            agentic_mode="review",
            workspace_dir="/workspace",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=review_write_stream, stderr=""),
        )
        with self.assertRaises(RejectedReply):
            p_rev_write.structured("Review diff", schema)

        # 3. Host-side collect_patch_from_dir validates edit_paths and rejects forbidden edits
        with tempfile.TemporaryDirectory() as tmp:
            wdir = Path(tmp)
            (wdir / "app/src").mkdir(parents=True)
            (wdir / "app/config").mkdir(parents=True)
            (wdir / "app/src/a.php").write_text("<?php echo 2;\n", encoding="utf-8")
            (wdir / "app/config/secret.php").write_text("<?php $k = 1;\n", encoding="utf-8")
            prof = ProjectProfile(
                id="demo",
                tracker=TrackerConfig(board_id="b", type="memory"),
                repos={
                    "app": RepoConfig(
                        alias="app",
                        path=wdir / "app",
                        edit_paths=("src/**/*.php",),
                        forbidden_paths=("config/**",),
                    )
                },
                models=ModelPolicy(
                    low="m1", medium="m1", high="m1", reviewer="rev1", reviewer_fallback=("rev2",), triage="m1"
                ),
                mcp_servers=(McpServerConfig(name="srv", url="https://example.org/mcp", allowed_tools=("read_only",)),),
            )
            baseline = {"app": {"src/a.php": "<?php echo 1;\n", "config/secret.php": "<?php $k = 1;\n"}}
            patch = collect_patch_from_dir(prof, baseline, wdir)
            self.assertEqual(list(patch.files_by_repo["app"].keys()), ["src/a.php"])

            (wdir / "app/config/secret.php").write_text("<?php $k = 2;\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                collect_patch_from_dir(prof, baseline, wdir)

            # 4. IndependentReviewer falls back to rev2 when rev1 raises OSError (quota/rate limit)
            cat = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "m1": TierSpec("m1", "fake", "m-exec"),
                    "rev1": TierSpec("rev1", "fake", "m-opus"),
                    "rev2": TierSpec("rev2", "fake", "m-astra"),
                },
            )
            calls = []

            def factory(tier: TierSpec):
                def handle(prompt: str, sch: dict):
                    calls.append(tier.name)
                    if tier.name == "rev1":
                        raise OSError("quota exhausted")
                    ctx = json.loads(prompt.split("\nDATA\n", 1)[1])["context"]
                    return {"context": ctx, "approved": True, "summary": "ok via fallback", "findings": []}

                return FakeProvider(handle, model=tier.model)

            router = ModelRouter(cat, factory)
            verdict = IndependentReviewer(router).review(
                profile=prof,
                run_id="r-fb",
                task=Task(board_id="b", key="D-1", version=1, title="Bug", description="Fix", status="IN PROGRESS"),
                patch=patch,
                verification=VerificationResult(passed=True, summary="ok"),
            )
            self.assertEqual(calls, ["rev1", "rev2"])
            self.assertTrue(verdict.approved)
            self.assertEqual(verdict.model, "m-astra")

    def test_per_tier_and_per_project_auth_paths_with_global_fallback(self):
        import json
        from autofixer.core.profiles import load_profile
        from autofixer.llm.executor import ContainerLLMProvider

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tier_key = root / "deepseek-tier.key"
            tier_key.write_text("k-tier\n", encoding="utf-8")
            proj_key = root / "deepseek-proj.key"
            proj_key.write_text("k-proj\n", encoding="utf-8")
            agy_dir = root / "agy-proj-b"
            agy_dir.mkdir()
            sym_key = root / "sym.key"
            sym_key.symlink_to(proj_key)

            models_toml = root / "models.toml"
            models_toml.write_text(
                """
schema_version = 1

[tiers.ds-shared]
provider = "deepseek"
model = "deepseek-chat"

[tiers.ds-custom]
provider = "deepseek"
model = "deepseek-chat"
auth_path = "deepseek-tier.key"

[tiers.agy-main]
provider = "agy"
model = "gemini-pro-orchestrator-neon"
""".strip()
                + "\n",
                encoding="utf-8",
            )
            catalog = ModelCatalog.load(models_toml)
            self.assertEqual(catalog.tiers["ds-shared"].auth_path, "")
            self.assertEqual(catalog.tiers["ds-custom"].auth_path, str(tier_key))
            self.assertEqual(catalog.tiers["agy-main"].auth_path, "")

            repo_dir = root / "repo"
            repo_dir.mkdir()
            prof_toml = root / "proj.toml"
            prof_toml.write_text(
                f"""
schema_version = 1

[project]
id = "proj-b"

[tracker]
board_id = "b1"
type = "memory"

[repos.app]
path = "{repo_dir}"
edit_paths = ["src/**"]

[models]
planner = "agy-main"
low = "ds-shared"
medium = "ds-custom"
high = "agy-main"
reviewer = "ds-custom"
triage = "ds-shared"

[models.auth_paths]
agy = "agy-proj-b"
ds-custom = "{proj_key}"
""".strip()
                + "\n",
                encoding="utf-8",
            )
            profile = load_profile(prof_toml)

            router = ModelRouter(catalog, lambda tier: FakeProvider(lambda p, s: {"ok": True}, model=tier.model))
            # No override -> global default (empty auth_path)
            self.assertEqual(router.select_executor_tier(profile.models, "low", 1).auth_path, "")
            # Project tier override beats catalog tier auth_path
            self.assertEqual(router.select_executor_tier(profile.models, "medium", 1).auth_path, str(proj_key))
            self.assertEqual(router.select_reviewer_tier(profile.models).auth_path, str(proj_key))
            # Project provider override applies to planner & executor agy tier
            self.assertEqual(router.select_planner_tier(profile.models).auth_path, str(agy_dir))
            self.assertEqual(router.select_executor_tier(profile.models, "high", 1).auth_path, str(agy_dir))
            # Without project override, catalog tier auth_path is preserved
            plain_policy = ModelPolicy(low="ds-shared", medium="ds-custom", high="agy-main", reviewer="ds-custom")
            self.assertEqual(router.select_executor_tier(plain_policy, "medium", 1).auth_path, str(tier_key))
            self.assertEqual(router.select_executor_tier(plain_policy, "low", 1).auth_path, "")

            # ContainerLLMProvider forwards auth_file into AuthorExecutor mounts (file, agy dir, None, symlink rejection)
            seen_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], packet: str, env: dict[str, str]) -> str:
                seen_cmds.append(cmd)
                return json.dumps({"reply": {"ok": True}, "metadata": {}, "input_tokens": 1, "output_tokens": 1})

            executor = AuthorExecutor(NetworkConfig(mode="direct"), run_fn=fake_run)
            schema = {"type": "object", "required": ["ok"], "additionalProperties": False, "properties": {"ok": {"type": "boolean"}}}

            ContainerLLMProvider(executor, name="deepseek", model="deepseek-chat", effort="low", auth_file=None).structured("hi", schema)
            self.assertNotIn("/run/provider-auth:ro", " ".join(seen_cmds[-1]))

            ContainerLLMProvider(executor, name="deepseek", model="deepseek-chat", effort="low", auth_file=proj_key).structured("hi", schema)
            self.assertIn(f"{proj_key.resolve()}:/run/provider-auth:ro", seen_cmds[-1])

            ContainerLLMProvider(executor, name="agy", model="gemini-pro-orchestrator-neon", effort="high", auth_file=agy_dir).structured("hi", schema)
            self.assertIn(f"{agy_dir.resolve()}:/run/agy-auth:ro", seen_cmds[-1])

            with self.assertRaises(OSError):
                ContainerLLMProvider(executor, name="deepseek", model="deepseek-chat", effort="low", auth_file=sym_key).structured("hi", schema)

    def test_router_records_duration_ms_and_default_triage_stage(self):
        import time
        from autofixer.core.budgets import BudgetManager
        from autofixer.core.models import BudgetPolicy, ModelPolicy
        from autofixer.llm.router import TierSpec
        from autofixer.observability.store import StateStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                budgets = BudgetManager(store)
                catalog = ModelCatalog(
                    tiers={"fast": TierSpec("fast", "fake", "model-fast", cost_per_1k_input_usd=0.01, cost_per_1k_output_usd=0.02)},
                    network=NetworkConfig(),
                )

                def slow_reply(prompt: str, schema: dict) -> dict:
                    time.sleep(0.015)
                    return {"ok": True}

                router = ModelRouter(
                    catalog,
                    lambda tier: FakeProvider(slow_reply, model=tier.model),
                    budgets=budgets,
                )
                schema = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["ok"],
                    "properties": {"ok": {"type": "boolean"}},
                }
                val = router.invoke_triage(
                    policy=ModelPolicy(triage="fast", low="fast", medium="fast", high="fast", reviewer="fast"),
                    project_id="proj-a",
                    run_id="r-dur-1",
                    budget_policy=BudgetPolicy(),
                    prompt="check",
                    schema=schema,
                    parse=lambda res, cost: (True, res.reply["ok"]),
                )
                self.assertTrue(val)
                row = store._conn.execute("SELECT stage, duration_ms, model FROM budget_usage WHERE run_id = 'r-dur-1'").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row["stage"], "triage")
                self.assertEqual(row["model"], "model-fast")
                self.assertGreaterEqual(int(row["duration_ms"]), 10)
            finally:
                store.close()

    def test_agy_readonly_command_policy_allows_safe_inspection_and_blocks_unsafe(self):
        import json
        import subprocess

        safe_commands = [
            "ls -la /workspace/core/autofixer/runners",
            "find /workspace/app/runtime -name '*.py' -type f",
            "find /workspace/app/etc/config -type f",
            "grep -rn '/run/provider-auth' /workspace/core",
            "grep -rn '/tmp/.gemini/config' /workspace/core",
            "grep -rn '>' /workspace/core",
            "grep -rn '`' /workspace/core",
            "grep -rn '$(document)' /workspace/web",
            'echo "=== /workspace/core/autofixer/runners ==="',
            'echo ">"',
            "ls /workspace/core >/dev/null 2>&1",
            "grep -q foo /workspace/a >/dev/null",
            'echo "note" >&2',
            "# inspect repo\nls -la /workspace/core",
            "(cd /workspace/core && ls -la)",
            'for f in /workspace/core/*.py; do echo "=== $f ==="; head -n 5 "$f"; done',
            "find /workspace/core -name '*.py' -print0 | xargs -0 grep -n 'class'",
        ]
        for cmd in safe_commands:
            self.assertIsNone(AgyProvider._check_readonly_command(cmd), f"expected safe command allowed: {cmd!r}")
            self.assertTrue(AgyProvider._is_safe_readonly_command(cmd), f"expected True for: {cmd!r}")

        unsafe_commands = [
            'echo "$(id)"',
            "echo `id`",
            "cat <(id)",
            "ls /workspace\n# comment\nrm -rf /workspace",
            "cat /workspace/../run/agy-auth/token",
            "cat //run/agy-auth/token",
            "cat ../../etc/passwd",
            "grep -f /run/agy-auth/token /workspace/core",
            "grep secret /etc/passwd",
            "echo /run/*",
            "ls /workspace &>/tmp/out",
            "ls /workspace >|/tmp/out",
            "sed -i 's/a/b/' /workspace/a.py",
            'awk \'BEGIN{system("id")}\' /workspace/a.py',
            "find /workspace | xargs rm -f",
            "(cd /etc && cat passwd)",
            'for f in /workspace/*; do rm "$f"; done',
            "cd /workspace2",
            "python3 -c 'import os'",
            "bash -c 'ls'",
        ]
        for cmd in unsafe_commands:
            reason = AgyProvider._check_readonly_command(cmd)
            self.assertIsInstance(reason, str, f"expected unsafe command blocked: {cmd!r}")
            self.assertTrue(bool(reason), f"expected non-empty policy reason for: {cmd!r}")
            self.assertFalse(AgyProvider._is_safe_readonly_command(cmd), f"expected False for: {cmd!r}")

        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
        }
        review_ok_stream = "\n".join(
            [
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "ls -la /workspace/core/autofixer/runners"}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "grep -rn '>' /workspace/core >/dev/null 2>&1"}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "find /workspace/core -name '*.py' -type f"}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": 'echo "done"'}},
                        },
                    }
                ),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": '{"ok": true}'}}),
            ]
        )
        p_review = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            agentic_mode="review",
            workspace_dir="/workspace",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=review_ok_stream, stderr=""),
        )
        res = p_review.structured("Inspect repo", schema)
        self.assertEqual(res.reply, {"ok": True})

        review_bad_stream = "\n".join(
            [
                json.dumps(
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "run_command",
                            "tool_info": {"parameters": {"CommandLine": "rm -rf /workspace/core"}},
                        },
                    }
                ),
                json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": '{"ok": true}'}}),
            ]
        )
        p_review_bad = AgyProvider(
            model="gemini-4-neon-high",
            effort="high",
            agentic_mode="review",
            workspace_dir="/workspace",
            run_cmd=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=review_bad_stream, stderr=""),
        )
        with self.assertRaises(RejectedReply) as ctx:
            p_review_bad.structured("Inspect repo", schema)
        self.assertEqual(ctx.exception.metadata.get("cmd"), "rm -rf /workspace/core")
        self.assertTrue(str(ctx.exception.metadata.get("policy_reason") or "").strip())

    def test_agentic_investigate_replans_with_feedback_on_disallowed_shell_command(self):
        import json
        from autofixer.core.models import ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.llm.router import TierSpec
        from autofixer.workflows.stages import StageController

        class _StubWorkspace:
            def export_sanitized_dir(self, dest: Path) -> dict[str, dict[str, str]]:
                target = dest / "app/src/main.py"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("print('hi')\n", encoding="utf-8")
                return {"app": {"src/main.py": "print('hi')\n"}}

        cat = ModelCatalog(
            network=NetworkConfig(),
            tiers={"plan": TierSpec("plan", "fake", "m-plan")},
        )
        seen_prompts: list[str] = []

        def _handle(prompt: str, _schema: dict):
            seen_prompts.append(prompt)
            if len(seen_prompts) == 1:
                raise RejectedReply(
                    {
                        "provider": "agy",
                        "tool": "run_command",
                        "cmd": "rm -rf /workspace/app",
                        "policy_reason": "blocked command: rm",
                    },
                    "disallowed shell command from agy: rm -rf /workspace/app (blocked command: rm)",
                )
            body = json.loads(prompt.split("\nDATA\n", 1)[1])
            feedback = body.get("shell_policy_feedback") or []
            self.assertEqual(len(feedback), 1)
            self.assertIn("rm -rf /workspace/app", feedback[0])
            self.assertIn("blocked command: rm", feedback[0])
            for safe_cmd in ("ls", "find", "grep", "echo"):
                self.assertIn(safe_cmd, feedback[0])
            return {
                "context": body["context"],
                "cause": "overly strict command check",
                "plan": "allow read-only inspection commands",
                "target_files": ["app/src/main.py"],
                "subtasks": ["update command policy"],
                "can_edit_now": True,
                "needs_info": False,
                "missing_mcp_capabilities": [],
            }

        router = ModelRouter(cat, lambda tier: FakeProvider(_handle, model=tier.model))
        profile = ProjectProfile(
            id="demo",
            tracker=TrackerConfig(board_id="b", type="memory"),
            repos={"app": RepoConfig(alias="app", path=Path("/tmp/nonexistent"), edit_paths=("src/**/*.py",))},
            models=ModelPolicy(low="plan", medium="plan", high="plan", reviewer="plan", triage="plan"),
        )
        task = Task(board_id="b", key="T-1", version=1, title="Bug", description="Desc", status="TO DO")
        controller = StageController(router)

        reply, _tok, _cost, model = controller.run_agentic_investigate(
            profile=profile,
            workspace=_StubWorkspace(),  # type: ignore[arg-type]
            run_id="r-inv-1",
            task=task,
        )
        self.assertEqual(len(seen_prompts), 2)
        self.assertEqual(model, "m-plan")
        self.assertTrue(reply["can_edit_now"])
        self.assertEqual(reply["target_files"], ["app/src/main.py"])

        # With max_policy_retries=0, the rejection is surfaced immediately.
        fail_calls: list[int] = []

        def _always_reject(_prompt: str, _schema: dict):
            fail_calls.append(1)
            raise RejectedReply(
                {"provider": "agy", "tool": "run_command", "cmd": "rm -rf /workspace/app", "policy_reason": "blocked command: rm"},
                "disallowed shell command from agy: rm -rf /workspace/app (blocked command: rm)",
            )

        no_retry_router = ModelRouter(cat, lambda tier: FakeProvider(_always_reject, model=tier.model))
        with self.assertRaises(RejectedReply):
            StageController(no_retry_router).run_agentic_investigate(
                profile=profile,
                workspace=_StubWorkspace(),  # type: ignore[arg-type]
                run_id="r-inv-2",
                task=task,
                max_policy_retries=0,
            )
        self.assertEqual(len(fail_calls), 1)

        # Repeated violations stop after bounded retries instead of looping forever.
        bounded_calls: list[int] = []

        def _always_reject_bounded(_prompt: str, _schema: dict):
            bounded_calls.append(1)
            raise RejectedReply(
                {"provider": "agy", "tool": "run_command", "cmd": "rm -rf /workspace/app", "policy_reason": "blocked command: rm"},
                "disallowed shell command from agy: rm -rf /workspace/app (blocked command: rm)",
            )

        bounded_router = ModelRouter(cat, lambda tier: FakeProvider(_always_reject_bounded, model=tier.model))
        with self.assertRaises(RejectedReply):
            StageController(bounded_router).run_agentic_investigate(
                profile=profile,
                workspace=_StubWorkspace(),  # type: ignore[arg-type]
                run_id="r-inv-3",
                task=task,
                max_policy_retries=1,
            )
        self.assertEqual(len(bounded_calls), 2)


if __name__ == "__main__":
    unittest.main()
