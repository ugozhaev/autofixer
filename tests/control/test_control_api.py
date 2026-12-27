import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from uuid import uuid4

from autofixer.control.http import ControlHttpServer
from autofixer.control.service import ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore


class TestControlApi(unittest.TestCase):
    def _req(self, url: str, *, method: str = "GET", token: str | None = None, body: dict | None = None, idem: str | None = None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if idem:
            headers["Idempotency-Key"] = idem
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_scopes_idempotency_openapi_and_sse(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            service = ControlService(store=store, journal=journal, budgets=budgets)
            server = ControlHttpServer(
                service,
                tokens={"t-read": "read", "t-intake": "intake", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                st, spec = self._req(f"{base}/openapi.json")
                self.assertEqual(st, 200)
                self.assertEqual(spec["openapi"], "3.1.0")
                self.assertIn("/api/v1/events", spec["paths"])

                # Read token cannot pause
                st, _ = self._req(f"{base}/api/v1/control/pause", method="POST", token="t-read", body={})
                self.assertEqual(st, 403)

                # Intake token can submit idea with idempotency
                st1, r1 = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-intake",
                    body={"source": "telegram", "text": "Add dark mode"},
                    idem="idem-idea-1",
                )
                st2, r2 = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-intake",
                    body={"source": "telegram", "text": "Add dark mode"},
                    idem="idem-idea-1",
                )
                self.assertEqual(st1, 200)
                self.assertEqual(st2, 200)
                self.assertEqual(r1["idea"]["idea_id"], r2["idea"]["idea_id"])

                # Control token can pause & approve idempotently; list_approvals/list_runs include human_summary
                resumed_tickets: list[tuple[str, str, str]] = []
                service.approval_resume_handler = lambda pid, tk, kind: (
                    resumed_tickets.append((pid, tk, kind))
                    or {"resumed": True, "task_key": tk, "moved_to": "TO DO"}
                )
                store.upsert_run(run_id="r1", project_id="p1", board_id="b1", task_key="P-1", task_version=1, status="awaiting_approval", summary="Plan ready")
                store.create_approval(
                    "ap-1",
                    "r1",
                    "p1",
                    "feature_plan",
                    {
                        "task_key": "P-1",
                        "task_title": "Improve chart contrast",
                        "analysis": {"cause": "Bars are too faint on dark background."},
                        "plan": {"plan": "Increase bar fill contrast.", "paths": ["web/chart.php"]},
                    },
                )
                st_list, ap_list = self._req(f"{base}/api/v1/approvals?status=pending", token="t-read")
                self.assertEqual(st_list, 200)
                self.assertEqual(ap_list["approvals"][0]["task_key"], "P-1")
                self.assertIn("Improve chart contrast", ap_list["approvals"][0]["human_summary"])
                self.assertIn("Затронет файлов: 1", ap_list["approvals"][0]["human_summary"])

                st_runs, runs_list = self._req(f"{base}/api/v1/runs?limit=5", token="t-read")
                self.assertEqual(st_runs, 200)
                self.assertTrue(runs_list["runs"][0]["human_summary"])

                st_ap1, ap1 = self._req(f"{base}/api/v1/approvals/ap-1/approve", method="POST", token="t-ctrl", body={}, idem="ap-idem")
                st_ap2, ap2 = self._req(f"{base}/api/v1/approvals/ap-1/approve", method="POST", token="t-ctrl", body={}, idem="ap-idem")
                self.assertEqual(st_ap1, 200)
                self.assertEqual(st_ap2, 200)
                self.assertEqual(ap1["approval"]["status"], "approved")
                self.assertEqual(ap2["approval"]["status"], "approved")
                self.assertEqual(ap1["resumed_ticket"]["moved_to"], "TO DO")
                self.assertEqual(resumed_tickets, [("p1", "P-1", "feature_plan")])

                # Approving mcp_capability_needed creates a follow-up MCP extension ticket via intake_handler
                created_followups: list[tuple[str, str, str]] = []
                service.intake_handler = lambda source, actor, project_id, text, **kw: (
                    created_followups.append((source, project_id, text))
                    or {"ticket_key": "P-99", "ticket_url": "https://board/P-99"}
                )
                store.upsert_run(run_id="r2", project_id="p1", board_id="b1", task_key="P-2", task_version=1, status="awaiting_approval")
                store.create_approval(
                    "ap-mcp",
                    "r2",
                    "p1",
                    "mcp_capability_needed",
                    {"task_key": "P-2", "missing_mcp_capabilities": ["view=task: expose data_count"], "summary": "Need data_count"},
                )
                st_mcp, ap_mcp = self._req(f"{base}/api/v1/approvals/ap-mcp/approve", method="POST", token="t-ctrl", body={}, idem="ap-mcp-1")
                self.assertEqual(st_mcp, 200)
                self.assertEqual(ap_mcp["followup_ticket"], "P-99")
                self.assertEqual(len(created_followups), 1)
                self.assertIn("data_count", created_followups[0][2])

                # Two-step operator-confirmed PR merge chain (read 403 -> preflight -> conflict abort -> confirmed merge)
                from autofixer.core.models import CrossRepoConfig, DeliveryPolicy, ProjectProfile, RepoConfig, TrackerConfig
                from autofixer.vcs.hosting.base import PRStatus

                merged_order: list[str] = []
                blocked_flag = [True]

                class _FakeHost:
                    def get_pr_status(self, *, repo_cfg, pr_url):
                        if repo_cfg.alias == "mcp" and blocked_flag[0]:
                            return PRStatus(state="open", mergeable=False, merged=False, number=42, draft=False)
                        return PRStatus(state="open", mergeable=True, merged=False, number=10, draft=False)

                    def merge_pr(self, *, repo_cfg, pr_url):
                        merged_order.append(repo_cfg.alias)
                        return {"provider": repo_cfg.delivery.provider, "number": 10, "state": "merged"}

                post_hook_calls: list[tuple[str, str, str]] = []
                service.profiles["p1"] = ProjectProfile(
                    id="p1",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={
                        "web": RepoConfig(
                            alias="web",
                            path=Path(tmp) / "missing-web",
                            base="origin/master",
                            edit_paths=("src/**",),
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
                        ),
                        "mcp": RepoConfig(
                            alias="mcp",
                            path=Path(tmp) / "missing-mcp",
                            base="origin/main",
                            edit_paths=("src/**",),
                            delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", repo="org/mcp", target_branch="main"),
                        ),
                    },
                    cross_repo=CrossRepoConfig(merge_order=("web", "mcp")),
                )
                service.hosting_factory = lambda prov: _FakeHost()
                service.merge_post_hook = lambda pid, tk, prs, actor: (
                    post_hook_calls.append((pid, tk, actor)) or {"commented": True, "unblocked": ["P-5"]}
                )
                store.upsert_run(
                    run_id="r-merge",
                    project_id="p1",
                    board_id="b1",
                    task_key="P-4",
                    task_version=1,
                    status="published",
                    branch="repair/p-4-v1",
                    pr_urls={
                        "mcp": "https://git.example.com/org/mcp/pulls/42",
                        "web": "https://bitbucket.org/org/web/pull-requests/10",
                    },
                )

                st_m403, _ = self._req(f"{base}/api/v1/runs/r-merge/merge", method="POST", token="t-read", body={"confirm": False})
                self.assertEqual(st_m403, 403)

                st_pre, pre = self._req(f"{base}/api/v1/runs/r-merge/merge", method="POST", token="t-ctrl", body={"confirm": False})
                self.assertEqual(st_pre, 200)
                self.assertFalse(pre["ready"])
                self.assertEqual(pre["order"], ["web", "mcp"])
                self.assertEqual(merged_order, [])

                # Confirmed merge while blocked must abort before merging ANY repo
                st_blk, blk = self._req(f"{base}/api/v1/runs/r-merge/merge", method="POST", token="t-ctrl", body={"confirm": True}, idem="m-blk")
                self.assertEqual(st_blk, 200)
                self.assertFalse(blk["merged"])
                self.assertEqual(merged_order, [])

                # Once mergeable -> confirmed merge executes strictly web -> mcp, marks merged, fires post hook, and is idempotent
                blocked_flag[0] = False
                st_ok1, ok1 = self._req(f"{base}/api/v1/runs/r-merge/merge", method="POST", token="t-ctrl", body={"confirm": True}, idem="m-ok")
                st_ok2, ok2 = self._req(f"{base}/api/v1/runs/r-merge/merge", method="POST", token="t-ctrl", body={"confirm": True}, idem="m-ok")
                self.assertEqual(st_ok1, 200)
                self.assertEqual(st_ok2, 200)
                self.assertTrue(ok1["merged"])
                self.assertTrue(ok2["merged"])
                self.assertEqual(merged_order, ["web", "mcp"])
                self.assertEqual(store.get_run("r-merge")["status"], "merged")
                self.assertEqual(ok1["post_merge"]["unblocked"], ["P-5"])
                self.assertEqual(len(post_hook_calls), 1)

                # SSE stream receives live emitted event
                def emit_soon():
                    time.sleep(0.1)
                    journal.emit(str(uuid4()), "verify", "confirmed", {"ok": True}, project_id="p1")

                t = threading.Thread(target=emit_soon)
                t.start()
                req = urllib.request.Request(
                    f"{base}/api/v1/events?max_events=1",
                    headers={"Authorization": "Bearer t-read"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    sse_body = resp.read().decode("utf-8")
                t.join()
                self.assertIn("event: verify", sse_body)
            finally:
                server.stop()
                store.close()


if __name__ == "__main__":
    unittest.main()
