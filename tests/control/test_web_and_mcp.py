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
                    self.assertIn("Autofixer Control Panel", html)
                with urllib.request.urlopen(f"http://{host}:{port}/app.js", timeout=5) as resp:
                    self.assertIn("/api/v1/status", resp.read().decode("utf-8"))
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
                self.assertIn("autofixer_submit_intake", tool_names)
                self.assertIn("autofixer_pause", tool_names)

                # Read scope can query status but cannot pause
                st_resp = read_mcp.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "autofixer_status", "arguments": {}}})
                self.assertFalse(st_resp["result"]["isError"])
                self.assertTrue(st_resp["result"]["structuredContent"]["ok"])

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


if __name__ == "__main__":
    unittest.main()
