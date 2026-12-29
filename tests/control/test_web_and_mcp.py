import io
import json
from pathlib import Path
import tempfile
import unittest
import urllib.request

from autofixer.control.http import ControlHttpServer
from autofixer.control.mcp import McpServer, run_stdio_mcp
from autofixer.control.service import AuthContext, ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore


class TestWebAndMcp(unittest.TestCase):
    def test_embedded_web_ui_is_served_over_control_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            service = ControlService(store=store, journal=EventJournal(store, component="control"), budgets=BudgetManager(store))
            server = ControlHttpServer(service, tokens={"t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            try:
                with urllib.request.urlopen(f"http://{host}:{port}/", timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200)
                    self.assertIn("no-cache", resp.headers.get("Cache-Control", ""))
                    self.assertIn("Autofixer Control Panel", html)
                    self.assertIn("telegram-web-app.js", html)
                    self.assertIn('id="tasksTab"', html)
                    self.assertIn('id="projectsTab"', html)
                    self.assertIn('id="costsTab"', html)
                    self.assertIn('id="costMetricChips"', html)
                    self.assertIn("Статистика", html)
                    self.assertIn('id="modalBackdrop"', html)
                    self.assertIn('id="statusSummaryBar"', html)
                    self.assertIn('id="projectFilterChips"', html)
                    self.assertIn('id="serviceBadges"', html)
                    self.assertIn('id="analyzeIntakeBtn"', html)
                    self.assertIn('id="saveIdeaOnlyBtn"', html)
                    self.assertIn('id="intakeResult"', html)
                    self.assertIn('id="panelDialogBtn"', html)
                    self.assertIn('id="dialogPane"', html)
                with urllib.request.urlopen(f"http://{host}:{port}/app.js", timeout=5) as resp:
                    js = resp.read().decode("utf-8")
                    self.assertIn("/api/v1/auth/telegram", js)
                    self.assertIn("/api/v1/auth/session", js)
                    self.assertIn('credentials: "same-origin"', js)
                    self.assertIn("checkExistingSession", js)
                    self.assertIn("tgWebApp.close", js)
                    self.assertIn("/api/v1/status", js)
                    self.assertIn("/api/v1/services/check", js)
                    self.assertIn("/api/v1/tasks", js)
                    self.assertIn("/api/v1/projects", js)
                    self.assertIn("/api/v1/models", js)
                    self.assertIn("/api/v1/sprints", js)
                    self.assertIn("/api/v1/stats", js)
                    self.assertIn("formatDuration", js)
                    self.assertIn("STATS_METRICS", js)
                    self.assertIn("/api/v1/intake", js)
                    self.assertIn("/api/v1/panel/messages", js)
                    self.assertIn("auto_intent", js)
                    self.assertIn("dry_run", js)
                    self.assertIn("/limits", js)
                    self.assertIn("/messages", js)
                    self.assertIn("/queue", js)
                with urllib.request.urlopen(f"http://{host}:{port}/style.css", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    css = resp.read().decode("utf-8")
                    self.assertIn(".split-view", css)
                    self.assertIn(".dialog-pane", css)
            finally:
                server.stop()
                store.close()

    def test_mcp_server_tools_and_scope_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                service = ControlService(store=store, journal=EventJournal(store, component="control"), budgets=BudgetManager(store))
                read_mcp = McpServer(service, AuthContext(actor="mcp", scope="read"))
                init_resp = read_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
                self.assertEqual(init_resp["result"]["serverInfo"]["name"], "autofixer")

                tools = read_mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
                tool_names = {t["name"] for t in tools}
                self.assertIn("autofixer_status", tool_names)
                self.assertIn("autofixer_stats", tool_names)
                self.assertIn("autofixer_list_models", tool_names)
                self.assertIn("autofixer_set_models", tool_names)
                self.assertIn("autofixer_submit_intake", tool_names)
                self.assertIn("autofixer_pause", tool_names)

                # Read scope can query status and stats, but cannot pause
                st_resp = read_mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "autofixer_status", "arguments": {}}})
                self.assertFalse(st_resp["result"]["isError"])
                self.assertTrue(st_resp["result"]["structuredContent"]["ok"])

                stats_resp = read_mcp.handle_request({"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "autofixer_stats", "arguments": {"period": "7d"}}})
                self.assertFalse(stats_resp["result"]["isError"])
                self.assertIn("totals", stats_resp["result"]["structuredContent"])
                self.assertIn("by_status", stats_resp["result"]["structuredContent"])

                bad_stats = read_mcp.handle_request({"jsonrpc": "2.0", "id": 32, "method": "tools/call", "params": {"name": "autofixer_stats", "arguments": {"period": "invalid"}}})
                self.assertTrue(bad_stats["result"]["isError"])

                deny = read_mcp.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "autofixer_pause", "arguments": {}}})
                self.assertTrue(deny["result"]["isError"])

                # Control scope over stdio works end-to-end
                inp = io.StringIO(
                    json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "autofixer_submit_intake", "arguments": {"text": "Add metrics"}}}) + "\n"
                )
                out = io.StringIO()
                run_stdio_mcp(service, AuthContext(actor="mcp", scope="control"), stdin=inp, stdout=out)
                res = json.loads(out.getvalue().strip())
                self.assertFalse(res["result"]["isError"])
                self.assertEqual(res["result"]["structuredContent"]["idea"]["text"], "Add metrics")
            finally:
                store.close()

    def test_mcp_tracker_tools_and_dialog_tracker_cli(self):
        import contextlib
        import os
        from autofixer.cli import main as cli_main
        from autofixer.core.models import BudgetPolicy, DeliveryPolicy, ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            repo_dir = Path(tmp) / "repo"
            repo_dir.mkdir()
            prof = ProjectProfile(
                id="proj-x",
                mode="auto_bugfix",
                tracker=TrackerConfig(board_id="b-x", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                repos={"app": RepoConfig(alias="app", path=repo_dir, base="main", delivery=DeliveryPolicy(mode="local_branch"))},
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )
            tracker = InMemoryTracker(prof.tracker, optimistic_locking=True)
            tracker.seed(Task(board_id="b-x", key="PRJ-1", version=1, title="Fix bug", description="Initial desc", status="IN PROGRESS"))
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[prof],
                tracker_lookup=lambda pid: tracker if pid == "proj-x" else None,
            )

            # MCP read scope can read tracker task, cannot comment/create
            read_mcp = McpServer(service, AuthContext(actor="mcp", scope="read"))
            tool_names = {t["name"] for t in read_mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
            for name in (
                "autofixer_list_tracker_tasks",
                "autofixer_get_tracker_task",
                "autofixer_post_tracker_comment",
                "autofixer_update_tracker_task",
                "autofixer_create_tracker_task",
                "autofixer_set_task_queue",
            ):
                self.assertIn(name, tool_names)

            r_get = read_mcp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "autofixer_get_tracker_task", "arguments": {"project_id": "proj-x", "task_key": "PRJ-1"}}})
            self.assertFalse(r_get["result"]["isError"])
            self.assertEqual(r_get["result"]["structuredContent"]["task"]["description"], "Initial desc")

            r_deny = read_mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "autofixer_post_tracker_comment", "arguments": {"project_id": "proj-x", "task_key": "PRJ-1", "text": "nope"}}})
            self.assertTrue(r_deny["result"]["isError"])

            # Control MCP updates description and requeues
            ctrl_mcp = McpServer(service, AuthContext(actor="mcp", scope="control"))
            r_upd = ctrl_mcp.handle_request({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "autofixer_update_tracker_task", "arguments": {"project_id": "proj-x", "task_key": "PRJ-1", "append_description": "Root cause found", "requeue": True}}})
            self.assertFalse(r_upd["result"]["isError"])
            self.assertIn("Root cause found", tracker.get_task("PRJ-1").description)
            self.assertEqual(tracker.get_task("PRJ-1").status, "TO DO")

            # CLI dialog-tracker talks to ControlHttpServer via env vars
            server = ControlHttpServer(service, tokens={"t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            old_env = dict(os.environ)
            try:
                os.environ["AUTOFIXER_URL"] = f"http://{host}:{port}"
                os.environ["AUTOFIXER_CONTROL_TOKEN"] = "t-ctrl"
                os.environ["AUTOFIXER_PROJECT_ID"] = "proj-x"
                os.environ["AUTOFIXER_TASK_KEY"] = "PRJ-1"

                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["dialog-tracker", "show"])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())["task"]["key"], "PRJ-1")

                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc2 = cli_main(["dialog-tracker", "comment", "--text", "Checked locally"])
                self.assertEqual(rc2, 0)
                self.assertIn("Checked locally", tracker.comments_for("PRJ-1"))

                buf3 = io.StringIO()
                with contextlib.redirect_stdout(buf3):
                    rc3 = cli_main(["dialog-tracker", "create", "--title", "Follow-up task", "--description", "Details"])
                self.assertEqual(rc3, 0)
                self.assertEqual(json.loads(buf3.getvalue())["task"]["title"], "Follow-up task")
            finally:
                os.environ.clear()
                os.environ.update(old_env)
                server.stop()
                store.close()

    def test_runtime_model_switching_across_http_mcp_and_messenger(self):
        import urllib.error
        from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import FakeProvider
        from autofixer.llm.router import ModelCatalog, ModelDefaults, ModelRouter, TierSpec
        from autofixer.messengers.base import IncomingMessage, MessengerGateway

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            budgets = BudgetManager(store)
            cat = ModelCatalog(
                network=NetworkConfig(),
                tiers={
                    "base": TierSpec("base", "fake", "m-base"),
                    "strong": TierSpec("strong", "fake", "m-strong"),
                    "rev": TierSpec("rev", "fake", "m-rev"),
                },
                defaults=ModelDefaults(worker="base", reviewer="rev", fast="base"),
            )
            router = ModelRouter(cat, lambda t: FakeProvider(lambda p, s: {"ok": True}, model=t.model), budgets=budgets)
            prof = ProjectProfile(
                id="p1",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=Path(tmp))},
                models=ModelPolicy(),
            )
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=budgets,
                profiles=[prof],
                router=router,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            try:
                def _req(method: str, path: str, body: dict | None = None, tok: str = "t-ctrl"):
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    req = urllib.request.Request(
                        f"http://{host}:{port}{path}",
                        data=data,
                        method=method,
                        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                m0 = _req("GET", "/api/v1/models", tok="t-read")
                self.assertEqual(m0["projects"]["p1"]["worker"], "base")

                # Global switch
                m1 = _req("POST", "/api/v1/models", {"worker": "strong"})
                self.assertEqual(m1["global_override"]["worker"], "strong")
                self.assertEqual(m1["projects"]["p1"]["worker"], "strong")

                # Unknown tier rejected 400
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    _req("POST", "/api/v1/models", {"worker": "nonexistent"})
                self.assertEqual(cm.exception.code, 400)

                # Per-project switch & reset via MCP
                ctrl_mcp = McpServer(service, AuthContext(actor="mcp", scope="control"))
                set_res = ctrl_mcp.handle_request({
                    "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "autofixer_set_models", "arguments": {"project_id": "p1", "worker": "base"}},
                })
                self.assertFalse(set_res["result"]["isError"])
                self.assertEqual(set_res["result"]["structuredContent"]["projects"]["p1"]["worker"], "base")

                # Telegram /model command
                gw = MessengerGateway(service, allowed_user_ids={"u1"})
                r_show = gw.handle(IncomingMessage(platform="telegram", user_id="u1", chat_id="c1", text="/model"))
                self.assertIn("base", r_show)
                r_set = gw.handle(IncomingMessage(platform="telegram", user_id="u1", chat_id="c1", text="/model p1 strong"))
                self.assertIn("strong", r_set)
                self.assertEqual(service.get_models(AuthContext("t", "read"))["projects"]["p1"]["worker"], "strong")
            finally:
                server.stop()
                store.close()

    def test_live_session_endpoints_in_openapi_web_and_herdr_mod(self) -> None:
        root = Path(__file__).resolve().parents[2]
        web_js = (root / "autofixer" / "control" / "web" / "app.js").read_text(encoding="utf-8")
        herdr_js = (root / "clients" / "herdr-mod" / "main.js").read_text(encoding="utf-8")
        for needle in (
            "/session/events",
            "/session/pause",
            "/session/message",
            "/session/resume",
            "/session/close",
            "Сессия",
            "Пауза",
        ):
            self.assertIn(needle, web_js)
            self.assertIn(needle, herdr_js)
        self.assertIn("/session/attach-command", herdr_js)
        self.assertIn("Терминал (agy)", herdr_js)
        # gpui-base Input and Textarea are `{ new(state) }` factories, not direct functions.
        self.assertNotRegex(herdr_js, r"\b(?:Textarea|Input)\s*\(")
        self.assertIn("Textarea.new(this.intakeInput)", herdr_js)
        self.assertIn("Textarea.new(this.liveSessionInput)", herdr_js)


if __name__ == "__main__":
    unittest.main()
