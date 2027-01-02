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
                self.assertIn("подтвердить или отклонить", ap_list["approvals"][0]["human_summary"])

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
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
                        ),
                        "mcp": RepoConfig(
                            alias="mcp",
                            path=Path(tmp) / "missing-mcp",
                            base="origin/main",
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

    def test_task_title_sanitization_task_feed_projects_and_sprints(self):
        from autofixer.core.models import DeliveryPolicy, ProjectProfile, RepoConfig, SprintPolicy, Task, TrackerConfig
        from autofixer.core.receipts import ReceiptStore
        from autofixer.workflows.engine import WorkflowEngine

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            receipts_a = ReceiptStore(Path(tmp) / "receipts-a.json")
            receipts_a.quarantine("TASK-2", {"reason": "flaky"}, "flaky")

            prof_a = ProjectProfile(
                id="proj-a",
                tracker=TrackerConfig(board_id="board-a", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=Path(tmp) / "repo-api",
                        base="origin/main",
                        delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/api", target_branch="main"),
                    )
                },
                sprint=SprintPolicy(use_active_sprint=True, refill_enabled=True, min_active_tasks=3, max_active_tasks=8),
            )
            prof_b = ProjectProfile(
                id="proj-b",
                tracker=TrackerConfig(board_id="board-b", type="github"),
                repos={
                    "core": RepoConfig(
                        alias="core",
                        path=Path(tmp) / "repo-core",
                        base="main",
                        delivery=DeliveryPolicy(mode="local_only"),
                    )
                },
            )
            sprint_calls: list[tuple[str, str, bool]] = []
            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof_a, prof_b],
                receipt_stores={"proj-a": receipts_a},
                sprint_handler=lambda action, pid, dry: (
                    sprint_calls.append((action, pid, dry))
                    or {"ok": True, "action": action, "project_id": pid, "items": [{"project_id": "proj-a", "active_count": 4}]}
                ),
            )

            # Sanitization at storage boundary + engine secret rejection
            store.upsert_run(
                run_id="r-san",
                project_id="proj-a",
                board_id="board-a",
                task_key="TASK-SAN",
                task_version=1,
                status="failed",
                task_title="Contact alice@example.com about billing",
                ticket_url="javascript:alert(1)",
            )
            san_run = store.get_run("r-san")
            assert san_run is not None
            self.assertNotIn("alice@example.com", san_run["task_title"])
            self.assertEqual(san_run["ticket_url"], "")

            # Tickets with token-like text are NOT rejected as status="rejected"
            engine = WorkflowEngine(router=None, runner=None, store=store, journal=journal, budgets=budgets)  # type: ignore[arg-type]
            secret_outcome = engine.execute(
                prof_a,
                Task(
                    board_id="board-a",
                    key="TASK-SEC",
                    version=1,
                    title="Leak ghp_1234567890abcdef1234567890abcdef1234",
                    description="secret token",
                    status="todo",
                    url="https://tracker.example.com/TASK-SEC",
                ),
            )
            self.assertNotEqual(secret_outcome.status, "rejected")

            # Backfill updates historical runs without title while rejecting unsafe URLs/secrets
            store.upsert_run(
                run_id="r-hist", project_id="proj-a", board_id="board-a", task_key="TASK-HIST", task_version=1,
                status="failed",
            )
            self.assertIn(("proj-a", "TASK-HIST"), store.list_tasks_missing_title())
            updated_rows = store.backfill_task_metadata(
                "proj-a", "TASK-HIST", task_title="Fix historical crash for bob@example.com", ticket_url="https://tracker.example.com/TASK-HIST"
            )
            self.assertEqual(updated_rows, 1)
            hist_run = store.get_run("r-hist")
            assert hist_run is not None
            self.assertIn("Fix historical crash", hist_run["task_title"])
            self.assertNotIn("bob@example.com", hist_run["task_title"])
            self.assertEqual(hist_run["ticket_url"], "https://tracker.example.com/TASK-HIST")
            self.assertNotIn(("proj-a", "TASK-HIST"), store.list_tasks_missing_title())

            # Multi-attempt task (3 runs collapsed to 1) + active stage event
            store.upsert_run(
                run_id="r-t1-v1", project_id="proj-a", board_id="board-a", task_key="TASK-1", task_version=1,
                work_type="bug", status="failed", task_title="Fix login timeout", ticket_url="https://tracker.example.com/TASK-1",
                tokens_used=1000, cost_usd=0.50, summary="timeout",
            )
            store.upsert_run(
                run_id="r-t1-v2", project_id="proj-a", board_id="board-a", task_key="TASK-1", task_version=2,
                work_type="bug", status="failed", tokens_used=1500, cost_usd=0.75, summary="retry failed",
            )
            store.upsert_run(
                run_id="r-t1-v3", project_id="proj-a", board_id="board-a", task_key="TASK-1", task_version=3,
                work_type="bug", status="running", tokens_used=500, cost_usd=0.25,
            )
            journal.emit(str(uuid4()), "verify", "confirmed", {"ok": True}, project_id="proj-a", run_id="r-t1-v3", task_key="TASK-1", task_version=3)

            # Attention task (pending approval) + quarantined
            store.upsert_run(
                run_id="r-t2-v1", project_id="proj-a", board_id="board-a", task_key="TASK-2", task_version=1,
                work_type="feature", status="awaiting_approval", task_title="Add export CSV", tokens_used=4000, cost_usd=3.0,
            )
            store.create_approval("ap-t2", "r-t2-v1", "proj-a", "feature_plan", {"task_key": "TASK-2", "task_title": "Add export CSV"})

            # Done task in proj-b
            store.upsert_run(
                run_id="r-b1-v1", project_id="proj-b", board_id="board-b", task_key="CORE-9", task_version=1,
                work_type="chore", status="merged", task_title="Bump deps", tokens_used=200, cost_usd=0.1,
            )

            # Daily usage + board_poll event for proj-a
            day = str(budgets.snapshot()["day"])
            store.add_budget_usage(day, "proj-a", "r-t1-v3", 3000, 1.5)
            journal.emit(str(uuid4()), "board_poll", "confirmed", {"pending": 2, "keys": ["TASK-1", "TASK-2"]}, project_id="proj-a")

            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                st_spec, spec = self._req(f"{base}/openapi.json")
                self.assertEqual(st_spec, 200)
                for route in ("/api/v1/tasks", "/api/v1/tasks/{project_id}/{task_key}", "/api/v1/projects/{project_id}", "/api/v1/sprints", "/api/v1/sprints/refill"):
                    self.assertIn(route, spec["paths"])

                # Aggregated feed: attention-first order (TASK-2 approval -> TASK-1 running -> problems; github merged CORE-9 archived)
                st_t, tasks_resp = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st_t, 200)
                self.assertEqual(tasks_resp["status_counts"]["all"], 5)
                self.assertEqual(tasks_resp["status_counts"]["active"], 1)
                self.assertEqual(tasks_resp["status_counts"]["attention"], 1)
                self.assertEqual(tasks_resp["status_counts"]["problem"], 3)
                self.assertEqual(tasks_resp["status_counts"]["done"], 0)
                self.assertEqual(tasks_resp["archived_done_count"], 1)
                st_arch_all, arch_all = self._req(f"{base}/api/v1/tasks?include_archived=true", token="t-read")
                self.assertEqual(st_arch_all, 200)
                self.assertEqual(arch_all["status_counts"]["all"], 6)
                self.assertEqual(arch_all["status_counts"]["done"], 1)
                self.assertEqual(tasks_resp["tasks"][0]["task_key"], "TASK-2")
                self.assertEqual(tasks_resp["tasks"][1]["task_key"], "TASK-1")
                self.assertEqual(tasks_resp["tasks"][1]["attempts_count"], 3)
                self.assertAlmostEqual(tasks_resp["tasks"][1]["total_cost_usd"], 1.5, places=4)
                self.assertEqual(tasks_resp["tasks"][1]["task_title"], "Fix login timeout")
                self.assertEqual(tasks_resp["tasks"][1]["current_stage"], "verify")

                # Filter by project + status_group + sort by cost
                st_f, filt = self._req(f"{base}/api/v1/tasks?project_id=proj-a&status_group=attention&sort=cost", token="t-read")
                self.assertEqual(st_f, 200)
                self.assertEqual(len(filt["tasks"]), 1)
                self.assertEqual(filt["tasks"][0]["task_key"], "TASK-2")
                self.assertEqual(filt["status_counts"]["all"], 5)

                # Sort by attempts puts TASK-1 (3 attempts) first
                st_a, by_att = self._req(f"{base}/api/v1/tasks?sort=attempts", token="t-read")
                self.assertEqual(st_a, 200)
                self.assertEqual(by_att["tasks"][0]["task_key"], "TASK-1")

                # Task detail + 404
                st_d, det = self._req(f"{base}/api/v1/tasks/proj-a/TASK-1", token="t-read")
                self.assertEqual(st_d, 200)
                self.assertEqual(len(det["attempts"]), 3)
                self.assertEqual(det["latest_run"]["events"][0]["stage"], "verify")
                st_d2, det2 = self._req(f"{base}/api/v1/tasks/proj-a/TASK-2", token="t-read")
                self.assertEqual(st_d2, 200)
                self.assertTrue(det2["quarantined"])
                self.assertEqual(det2["pending_approval"]["approval_id"], "ap-t2")
                st_404, _ = self._req(f"{base}/api/v1/tasks/proj-a/NO-SUCH", token="t-read")
                self.assertEqual(st_404, 404)

                # Enriched projects + project detail + 404
                st_p, projs = self._req(f"{base}/api/v1/projects", token="t-read")
                self.assertEqual(st_p, 200)
                pa = next(p for p in projs["projects"] if p["id"] == "proj-a")
                self.assertAlmostEqual(pa["usage"]["daily_cost_usd"], 1.5, places=4)
                self.assertEqual(pa["usage"]["daily_tokens"], 3000)
                self.assertEqual(pa["last_poll"]["pending"], 2)
                self.assertTrue(pa["sprint_enabled"])

                st_pd, pdet = self._req(f"{base}/api/v1/projects/proj-a", token="t-read")
                self.assertEqual(st_pd, 200)
                self.assertEqual(pdet["repos"]["api"]["target_branch"], "main")
                self.assertTrue(pdet["sprint_config"]["refill_enabled"])
                self.assertGreaterEqual(len(pdet["recent_events"]), 1)

                st_p404, _ = self._req(f"{base}/api/v1/projects/missing", token="t-read")
                self.assertEqual(st_p404, 404)

                # Sprint endpoints (read allowed on GET, 403 on POST, control idempotent on POST)
                st_sp, sp = self._req(f"{base}/api/v1/sprints?project_id=proj-a", token="t-read")
                self.assertEqual(st_sp, 200)
                self.assertEqual(sp["action"], "status")
                st_rf403, _ = self._req(f"{base}/api/v1/sprints/refill", method="POST", token="t-read", body={"project_id": "proj-a"})
                self.assertEqual(st_rf403, 403)
                st_rf1, rf1 = self._req(f"{base}/api/v1/sprints/refill", method="POST", token="t-ctrl", body={"project_id": "proj-a"}, idem="sp-1")
                st_rf2, rf2 = self._req(f"{base}/api/v1/sprints/refill", method="POST", token="t-ctrl", body={"project_id": "proj-a"}, idem="sp-1")
                self.assertEqual(st_rf1, 200)
                self.assertEqual(st_rf2, 200)
                self.assertEqual(rf1, rf2)
                self.assertEqual(sum(1 for a, _, _ in sprint_calls if a == "refill"), 1)
            finally:
                server.stop()
                store.close()

    def test_project_limits_task_project_dialogs_board_sync_and_cost_analytics(self):
        from autofixer.core.models import BudgetPolicy, DeliveryPolicy, ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.core.receipts import ReceiptStore
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import ProviderResult
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            receipts = ReceiptStore(Path(tmp) / "receipts-a.json")
            receipts.quarantine("TASK-10", {"reason": "stale"}, "stale")

            prof_a = ProjectProfile(
                id="proj-a",
                tracker=TrackerConfig(board_id="board-a", type="memory", todo="TO DO", review="IN REVIEW"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=Path(tmp) / "repo-api",
                        base="main",
                        verify_commands=("pytest",),
                        delivery=DeliveryPolicy(mode="local_only"),
                    )
                },
                models=ModelPolicy(worker="fast", reviewer="fast", fast="fast"),
                budgets=BudgetPolicy(daily_cost_usd=5.0, daily_tokens=500_000, max_cost_usd_per_task=2.0, max_tokens_per_task=100_000),
            )

            class _FakeProvider:
                def __init__(self, tier: TierSpec):
                    self.tier = tier

                def structured(self, prompt: str, schema: dict) -> ProviderResult:
                    reply = "Ответ по контексту (proj-a)"
                    return ProviderResult(
                        reply={"reply": reply},
                        metadata={"model": self.tier.model, "provider": self.tier.provider},
                        input_tokens=120,
                        output_tokens=80,
                    )

            catalog = ModelCatalog(
                tiers={
                    "fast": TierSpec(
                        name="fast",
                        provider="mock",
                        model="mock-fast-v1",
                        cost_per_1k_input_usd=0.1,
                        cost_per_1k_output_usd=0.1,
                    )
                },
                network=NetworkConfig(),
            )
            real_router = ModelRouter(catalog, lambda tier: _FakeProvider(tier), budgets=budgets)

            comments_log: list[tuple[str, str, str, bool]] = []
            board_state = {"TASK-10": "TO DO", "TASK-11": "DONE"}

            def _sync_handler(pid: str, tk: str) -> dict:
                bs = board_state.get(tk, "TO DO")
                store.sync_task_board_state(pid, tk, board_status=bs)
                return {"synced": True, "board_status": bs}

            def _comment_handler(pid: str, tk: str, text: str, requeue: bool) -> dict:
                comments_log.append((pid, tk, text, requeue))
                if requeue:
                    board_state[tk] = "TO DO"
                return {"commented": True, "requeued": requeue, "board_status": board_state.get(tk, "TO DO")}

            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof_a],
                receipt_stores={"proj-a": receipts},
                task_sync_handler=_sync_handler,
                task_comment_handler=_comment_handler,
                router=real_router,
            )

            # Seed a budget_exhausted task (in TO DO) and a failed task (closed externally on board)
            store.upsert_run(
                run_id="r-10", project_id="proj-a", board_id="board-a", task_key="TASK-10", task_version=1,
                status="budget_exhausted", task_title="Fix timeout", cost_usd=6.0, tokens_used=20000,
            )
            store.sync_task_board_state("proj-a", "TASK-10", board_status="TO DO")
            store.upsert_run(
                run_id="r-11", project_id="proj-a", board_id="board-a", task_key="TASK-11", task_version=1,
                status="failed", task_title="External fix", cost_usd=1.2, tokens_used=5000,
            )
            # Legacy usage row (no model) + attributed usage row
            day = str(budgets.snapshot()["day"])
            store.add_budget_usage(day, "proj-a", "r-10", 20000, 6.0)
            store.add_budget_usage(day, "proj-a", "r-11", 5000, 1.2, model="gemini-pro", provider="agy", tier="high", input_tokens=4000, output_tokens=1000)

            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # 1) Before raising limits, TASK-10 is budget_exhausted (problem) because daily spend 7.2 > limit 5.0
                st_t1, t1 = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st_t1, 200)
                item10 = next(x for x in t1["tasks"] if x["task_key"] == "TASK-10")
                self.assertEqual(item10["effective_status"], "budget_exhausted")
                self.assertEqual(item10["status_group"], "problem")

                # 2) Limits endpoint enforces control scope + validation + immediate effect
                st_403, _ = self._req(f"{base}/api/v1/projects/proj-a/limits", method="POST", token="t-read", body={"daily_cost_usd": 25.0})
                self.assertEqual(st_403, 403)
                st_400, _ = self._req(f"{base}/api/v1/projects/proj-a/limits", method="POST", token="t-ctrl", body={"edit_paths": ["**"]})
                self.assertEqual(st_400, 400)
                st_lim, lim = self._req(
                    f"{base}/api/v1/projects/proj-a/limits", method="POST", token="t-ctrl",
                    body={"daily_cost_usd": 25.0, "max_concurrency": 3}, idem="lim-1",
                )
                self.assertEqual(st_lim, 200)
                self.assertTrue(lim["project"]["limits_overridden"])
                self.assertEqual(lim["project"]["budgets"]["daily_cost_usd"], 25.0)
                self.assertEqual(lim["project"]["default_budgets"]["daily_cost_usd"], 5.0)

                # Immediately after lifting the limit, TASK-10 transitions to queued!
                st_t2, t2 = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st_t2, 200)
                item10_after = next(x for x in t2["tasks"] if x["task_key"] == "TASK-10")
                self.assertEqual(item10_after["effective_status"], "queued")
                self.assertEqual(item10_after["status_group"], "queued")
                self.assertEqual(item10_after["last_run_status"], "budget_exhausted")

                # 3) External board sync moves externally closed TASK-11 from problem -> done
                st_sync, synced = self._req(f"{base}/api/v1/tasks/proj-a/TASK-11/sync", method="POST", token="t-ctrl", body={}, idem="sync-11")
                self.assertEqual(st_sync, 200)
                self.assertEqual(synced["task"]["board_status"], "DONE")
                self.assertEqual(synced["task"]["effective_status"], "closed_externally")
                self.assertEqual(synced["task"]["status_group"], "done")
                self.assertEqual(synced["task"]["last_run_status"], "failed")

                # 4) Task dialog: secret rejected, note_and_requeue posts comment + releases quarantine, chat returns AI reply
                st_sec, _ = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-10/messages", method="POST", token="t-ctrl",
                    body={"mode": "note", "text": "Token ghp_1234567890abcdef1234567890abcdef1234"},
                )
                self.assertEqual(st_sec, 400)

                st_note, note_res = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-10/messages", method="POST", token="t-ctrl",
                    body={"mode": "note_and_requeue", "text": "Check user@example.com case"}, idem="note-10",
                )
                self.assertEqual(st_note, 200)
                self.assertTrue(note_res["quarantine_released"])
                self.assertFalse(receipts.is_quarantined("TASK-10"))
                self.assertEqual(len(comments_log), 1)
                self.assertNotIn("user@example.com", comments_log[0][2])

                st_chat, chat_res = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-10/messages", method="POST", token="t-ctrl",
                    body={"mode": "chat", "text": "Почему не хватило бюджета?"}, idem="chat-10",
                )
                self.assertEqual(st_chat, 200)
                self.assertEqual(chat_res["reply"]["role"], "assistant")
                self.assertIn("proj-a", chat_res["reply"]["content"])

                # 5) Project dialog: note + intake + chat isolated from task thread
                st_pmsg, pmsg = self._req(
                    f"{base}/api/v1/projects/proj-a/messages", method="POST", token="t-ctrl",
                    body={"mode": "intake", "text": "Add latency dashboard"}, idem="pmsg-1",
                )
                self.assertEqual(st_pmsg, 200)
                self.assertEqual(pmsg["intake"]["idea"]["project_id"], "proj-a")
                st_plist, plist = self._req(f"{base}/api/v1/projects/proj-a/messages", token="t-read")
                self.assertEqual(st_plist, 200)
                self.assertEqual(len(plist["messages"]), 1)

                # 6) Cost analytics by model (with legacy bucket), task, project, and day
                st_cost, costs = self._req(f"{base}/api/v1/costs?period=7d", token="t-read")
                self.assertEqual(st_cost, 200)
                self.assertAlmostEqual(costs["totals"]["cost_usd"], 7.22, places=3)
                models = {m["model"]: m for m in costs["by_model"]}
                self.assertIn("(legacy)", models)
                self.assertTrue(models["(legacy)"]["legacy"])
                self.assertIn("gemini-pro", models)
                self.assertIn("mock-fast-v1", models)
                self.assertEqual(costs["by_task"][0]["task_key"], "TASK-10")
                self.assertEqual(costs["by_project"][0]["project_id"], "proj-a")
                self.assertEqual(costs["by_project"][0]["daily_limit_usd"], 25.0)
            finally:
                server.stop()
                store.close()

    def test_dialog_session_metering_and_tracker_bridge_http_api(self):
        from autofixer.control.dialog_usage import session_marker
        from autofixer.core.models import BudgetPolicy, DeliveryPolicy, ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.core.receipts import ReceiptStore
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            receipts = ReceiptStore(root / "receipts.json")
            receipts.quarantine("TASK-5", {"status": "needs_info"}, "needs_info")

            prof = ProjectProfile(
                id="proj-a",
                mode="auto_bugfix",
                tracker=TrackerConfig(board_id="b-a", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                repos={"app": RepoConfig(alias="app", path=repo_dir, base="main", delivery=DeliveryPolicy(mode="local_branch"))},
                models=ModelPolicy(),
                budgets=BudgetPolicy(daily_cost_usd=50.0, daily_tokens=500_000),
            )
            tracker = InMemoryTracker(prof.tracker, optimistic_locking=True)
            tracker.seed(Task(board_id="b-a", key="TASK-5", version=1, title="Filter bug", description="Initial desc", status="IN PROGRESS"))

            store.upsert_run(
                run_id="r-5", project_id="proj-a", board_id="b-a", task_key="TASK-5",
                task_version=1, status="needs_info", cost_usd=0.2, tokens_used=1000,
                task_title="Filter bug",
            )
            store.sync_task_board_state("proj-a", "TASK-5", board_status="IN PROGRESS")

            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof],
                receipt_stores={"proj-a": receipts},
                tracker_lookup=lambda pid: tracker if pid == "proj-a" else None,
                usage_home=fake_home,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # 1) Dialog session registration & scope enforcement
                st_403, _ = self._req(
                    f"{base}/api/v1/dialog-sessions", method="POST", token="t-read",
                    body={"project_id": "proj-a", "task_key": "TASK-5", "agent_key": "codex"},
                )
                self.assertEqual(st_403, 403)

                st_reg, reg = self._req(
                    f"{base}/api/v1/dialog-sessions", method="POST", token="t-ctrl",
                    body={"project_id": "proj-a", "task_key": "TASK-5", "agent_key": "codex", "terminal_id": "t99"},
                    idem="dlg-reg-1",
                )
                self.assertEqual(st_reg, 200)
                sid = reg["session"]["session_id"]
                self.assertEqual(reg["marker"], session_marker(sid))

                # Write fake codex rollout log matching session marker
                rf = fake_home / ".codex/sessions/2026/12/28/rollout-test.jsonl"
                rf.parent.mkdir(parents=True, exist_ok=True)
                rf.write_text(
                    "\n".join(
                        [
                            json.dumps({"type": "user", "payload": {"text": f"hi {reg['marker']}"}}),
                            json.dumps(
                                {
                                    "type": "token_usage_record",
                                    "payload": {
                                        "response_id": "resp-101",
                                        "model": "gpt-6-codex",
                                        "usage": {"input_tokens": 2000, "cached_input_tokens": 0, "output_tokens": 500},
                                    },
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

                # Sync session -> records delta once; repeat sync -> zero delta
                st_sync, synced = self._req(f"{base}/api/v1/dialog-sessions/{sid}/sync", method="POST", token="t-ctrl", body={})
                self.assertEqual(st_sync, 200)
                self.assertEqual(synced["delta"]["tokens"], 2500)
                self.assertGreater(synced["delta"]["cost_usd"], 0.0)

                st_sync2, synced2 = self._req(f"{base}/api/v1/dialog-sessions/{sid}/sync", method="POST", token="t-ctrl", body={})
                self.assertEqual(st_sync2, 200)
                self.assertEqual(synced2["delta"]["tokens"], 0)

                # Task detail and cost analytics reflect interactive dialog spend
                st_det, det = self._req(f"{base}/api/v1/tasks/proj-a/TASK-5", token="t-read")
                self.assertEqual(st_det, 200)
                self.assertEqual(det["task"]["dialog_tokens"], 2500)
                self.assertEqual(det["task"]["total_tokens"], 3500)
                self.assertGreater(det["task"]["total_cost_usd"], 0.2)

                st_cost, costs = self._req(f"{base}/api/v1/costs?period=7d&project_id=proj-a", token="t-read")
                self.assertEqual(st_cost, 200)
                self.assertEqual(costs["by_task"][0]["task_key"], "TASK-5")
                self.assertEqual(costs["by_model"][0]["model"], "gpt-6-codex")

                # Close session marks closed
                st_cls, closed = self._req(f"{base}/api/v1/dialog-sessions/{sid}/close", method="POST", token="t-ctrl", body={})
                self.assertEqual(st_cls, 200)
                self.assertEqual(closed["session"]["status"], "closed")

                # 2) Tracker bridge HTTP API: read, comment, update+requeue, create, secret rejection
                st_get, tdet = self._req(f"{base}/api/v1/tasks/proj-a/TASK-5/tracker", token="t-read")
                self.assertEqual(st_get, 200)
                self.assertEqual(tdet["task"]["description"], "Initial desc")

                st_sec, _ = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-5/tracker/comment", method="POST", token="t-ctrl",
                    body={"text": "token=ghp_123456789012345678901234567890123456"},
                )
                self.assertEqual(st_sec, 400)
                self.assertEqual(tracker.comments_for("TASK-5"), [])

                st_cmt403, _ = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-5/tracker/comment", method="POST", token="t-read",
                    body={"text": "safe comment"},
                )
                self.assertEqual(st_cmt403, 403)

                st_cmt, cmt = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-5/tracker/comment", method="POST", token="t-ctrl",
                    body={"text": "Repro confirmed for user@example.com"}, idem="trk-cmt-1",
                )
                self.assertEqual(st_cmt, 200)
                self.assertTrue(cmt["commented"])
                self.assertNotIn("user@example.com", tracker.comments_for("TASK-5")[0])

                st_upd, upd = self._req(
                    f"{base}/api/v1/tasks/proj-a/TASK-5/tracker/update", method="POST", token="t-ctrl",
                    body={"append_description": "Found exact repro in filter.php", "requeue": True}, idem="trk-upd-1",
                )
                self.assertEqual(st_upd, 200)
                self.assertTrue(upd["requeued"])
                self.assertTrue(upd["quarantine_released"])
                self.assertEqual(tracker.get_task("TASK-5").status, "TO DO")
                self.assertIn("Found exact repro in filter.php", tracker.get_task("TASK-5").description)
                self.assertFalse(receipts.is_quarantined("TASK-5"))

                # Board status synced immediately -> task is now queued
                st_det2, det2 = self._req(f"{base}/api/v1/tasks/proj-a/TASK-5", token="t-read")
                self.assertEqual(st_det2, 200)
                self.assertEqual(det2["task"]["effective_status"], "queued")

                st_cr, cr = self._req(
                    f"{base}/api/v1/projects/proj-a/tracker/tasks", method="POST", token="t-ctrl",
                    body={"title": "Follow-up ticket", "description": "Add regression test"}, idem="trk-cr-1",
                )
                self.assertEqual(st_cr, 200)
                self.assertEqual(cr["task"]["title"], "Follow-up ticket")

                st_ls, ls_res = self._req(f"{base}/api/v1/projects/proj-a/tracker/tasks?q=Follow-up", token="t-read")
                self.assertEqual(st_ls, 200)
                self.assertEqual(len(ls_res["tasks"]), 1)
            finally:
                server.stop()
                store.close()

    def test_service_health_endpoints_and_project_linked_services(self):
        from autofixer.control.health import ServiceDescriptor, ServiceHealthMonitor
        from autofixer.core.models import (
            BudgetPolicy,
            DeliveryPolicy,
            McpServerConfig,
            ModelPolicy,
            ProjectProfile,
            RepoConfig,
            RunnerConfig,
            TrackerConfig,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            p_a = ProjectProfile(
                id="proj-a",
                mode="standard",
                tracker=TrackerConfig(board_id="b-vibe", type="vibe", endpoint="https://tracker.example.test/api/mcp", project="PRJ"),
                repos={"api": RepoConfig(alias="api", path=repo_dir, delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket"))},
                runner=RunnerConfig(kind="docker"),
                mcp_servers=(McpServerConfig(name="vk-helper", url="https://mcp.example.test/mcp"),),
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )
            p_b = ProjectProfile(
                id="proj-b",
                mode="standard",
                tracker=TrackerConfig(board_id="b-gh", type="github", repo="org/repo"),
                repos={"web": RepoConfig(alias="web", path=repo_dir)},
                runner=RunnerConfig(kind="docker"),
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )

            def fake_probe(d: ServiceDescriptor):
                if d.subtype == "vibe":
                    return "auth_error", "HTTP 401"
                return "ok", "HTTP 200"

            mon = ServiceHealthMonitor([p_a, p_b], probe_fn=fake_probe)
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[p_a, p_b],
                health_monitor=mon,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # Read token cannot trigger check
                st_403, _ = self._req(f"{base}/api/v1/services/check", method="POST", token="t-read", body={})
                self.assertEqual(st_403, 403)

                # Control token triggers check
                st_chk, checked = self._req(f"{base}/api/v1/services/check", method="POST", token="t-ctrl", body={})
                self.assertEqual(st_chk, 200)
                by_name = {s["name"]: s for s in checked["services"]}
                self.assertEqual(by_name["Vibe"]["status"], "auth_error")
                self.assertEqual(by_name["GitHub"]["status"], "ok")

                # GET /api/v1/status surfaces tracker statuses
                st_st, status_res = self._req(f"{base}/api/v1/status", token="t-read")
                self.assertEqual(st_st, 200)
                top_names = {s["name"]: s["status"] for s in status_res["services"]}
                self.assertEqual(top_names["Vibe"], "auth_error")
                self.assertEqual(top_names["GitHub"], "ok")

                # GET /api/v1/projects/{id} isolates linked services per project
                st_pa, pa = self._req(f"{base}/api/v1/projects/proj-a", token="t-read")
                self.assertEqual(st_pa, 200)
                self.assertEqual([s["name"] for s in pa["services"]], ["Vibe", "Bitbucket", "vk-helper", "Docker"])
                st_pb, pb = self._req(f"{base}/api/v1/projects/proj-b", token="t-read")
                self.assertEqual(st_pb, 200)
                self.assertEqual([s["name"] for s in pb["services"]], ["GitHub", "Docker"])
            finally:
                server.stop()
                store.close()

    def test_task_queue_reordering_hold_and_unrun_board_items(self):
        from autofixer.core.models import BudgetPolicy, ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            prof = ProjectProfile(
                id="proj-q",
                mode="standard",
                tracker=TrackerConfig(board_id="b-q", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                repos={"app": RepoConfig(alias="app", path=repo_dir)},
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )
            # Seed 3 unrun TO DO items from board poll
            store.replace_board_queue_items(
                "b-q",
                [
                    {"task_key": "Q-1", "title": "First queued", "status": "TO DO", "board_position": 0},
                    {"task_key": "Q-2", "title": "Second queued", "status": "TO DO", "board_position": 1},
                    {"task_key": "Q-3", "title": "Third queued", "status": "TO DO", "board_position": 2},
                ],
            )
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[prof],
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # All 3 unrun tasks appear in queued feed with positions 1, 2, 3
                st_l, res_l = self._req(f"{base}/api/v1/tasks?status_group=queued", token="t-read")
                self.assertEqual(st_l, 200)
                self.assertEqual([(t["task_key"], t["queue_position"]) for t in res_l["tasks"]], [("Q-1", 1), ("Q-2", 2), ("Q-3", 3)])
                self.assertEqual(res_l["tasks"][0]["attempts_count"], 0)

                # Unrun task detail works cleanly
                st_d, det = self._req(f"{base}/api/v1/tasks/proj-q/Q-3", token="t-read")
                self.assertEqual(st_d, 200)
                self.assertEqual(det["task"]["queue_position"], 3)
                self.assertIsNone(det["latest_run"])

                # Read token cannot mutate queue
                st_403, _ = self._req(f"{base}/api/v1/tasks/proj-q/Q-3/queue", method="POST", token="t-read", body={"action": "top"})
                self.assertEqual(st_403, 403)

                # Secret in reason rejected
                st_400, _ = self._req(
                    f"{base}/api/v1/tasks/proj-q/Q-1/queue", method="POST", token="t-ctrl",
                    body={"action": "hold", "reason": "ghp_123456789012345678901234567890123456"},
                )
                self.assertEqual(st_400, 400)

                # Move Q-3 to top -> becomes #1
                st_top, top_res = self._req(f"{base}/api/v1/tasks/proj-q/Q-3/queue", method="POST", token="t-ctrl", body={"action": "top"}, idem="q-top-1")
                self.assertEqual(st_top, 200)
                self.assertEqual(top_res["queue_position"], 1)

                # Move Q-2 up -> swaps with Q-1 (order: Q-3, Q-2, Q-1)
                st_up, _ = self._req(f"{base}/api/v1/tasks/proj-q/Q-2/queue", method="POST", token="t-ctrl", body={"action": "up"}, idem="q-up-1")
                self.assertEqual(st_up, 200)
                st_l2, res_l2 = self._req(f"{base}/api/v1/tasks?status_group=queued", token="t-read")
                self.assertEqual(st_l2, 200)
                self.assertEqual([(t["task_key"], t["queue_position"]) for t in res_l2["tasks"]], [("Q-3", 1), ("Q-2", 2), ("Q-1", 3)])

                # Hold Q-3 -> excluded from positions, effective_status="held", sorted below runnable items
                st_h, h_res = self._req(
                    f"{base}/api/v1/tasks/proj-q/Q-3/queue", method="POST", token="t-ctrl",
                    body={"action": "hold", "reason": "Manual review first"}, idem="q-hold-1",
                )
                self.assertEqual(st_h, 200)
                self.assertTrue(h_res["control"]["held"])
                self.assertIsNone(h_res["queue_position"])

                st_l3, res_l3 = self._req(f"{base}/api/v1/tasks?status_group=queued", token="t-read")
                self.assertEqual(st_l3, 200)
                self.assertEqual(
                    [(t["task_key"], t["effective_status"], t["queue_position"]) for t in res_l3["tasks"]],
                    [("Q-2", "queued", 1), ("Q-1", "queued", 2), ("Q-3", "held", None)],
                )
                q3_row = next(t for t in res_l3["tasks"] if t["task_key"] == "Q-3")
                self.assertEqual(q3_row["simple_status"], "deferred")
                self.assertEqual(q3_row["status_reason"], "Отложено вручную (не брать)")

                # Unhold Q-3 -> back at #1 (priority preserved)
                st_uh, uh_res = self._req(f"{base}/api/v1/tasks/proj-q/Q-3/queue", method="POST", token="t-ctrl", body={"action": "unhold"}, idem="q-unhold-1")
                self.assertEqual(st_uh, 200)
                self.assertFalse(uh_res["control"]["held"])
                self.assertEqual(uh_res["queue_position"], 1)
            finally:
                server.stop()
                store.close()

    def test_closed_sprint_done_tasks_hidden_from_default_feed_and_obsolete_is_done(self):
        from autofixer.core.models import ProjectProfile, RepoConfig, SprintInfo, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            store = StateStore(root / "state.db")
            p_sp = ProjectProfile(
                id="proj-sp",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=TrackerConfig(board_id="b-sp", type="vibe", project="SP", done="Готово"),
            )
            p_no = ProjectProfile(
                id="proj-no",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=TrackerConfig(board_id="b-no", type="github", repo="o/r", done="closed"),
            )
            store.upsert_board_sprints(
                "b-sp",
                [
                    SprintInfo(id="sp-1", name="Sprint 1", status="closed", start_day="2026-12-21", end_day="2026-12-27"),
                    SprintInfo(id="sp-2", name="Sprint 2", status="active", start_day="2026-12-28", end_day="2027-01-03"),
                ],
            )
            # 1) Done task in closed sprint -> hidden by default
            store.upsert_run(
                run_id="r1", project_id="proj-sp", board_id="b-sp", task_key="SP-1",
                task_version=1, work_type="bug", complexity="low", status="merged", sprint_id="sp-1",
            )
            # 2) Problem task in closed sprint -> MUST remain visible
            store.upsert_run(
                run_id="r2", project_id="proj-sp", board_id="b-sp", task_key="SP-2",
                task_version=1, work_type="bug", complexity="low", status="failed", sprint_id="sp-1",
            )
            # 3) Obsolete task in active sprint -> grouped under done and visible during active sprint
            store.upsert_run(
                run_id="r3", project_id="proj-sp", board_id="b-sp", task_key="SP-3",
                task_version=1, work_type="bug", complexity="low", status="obsolete", sprint_id="sp-2",
            )
            # 4) Custom done board_status on active sprint -> done and visible
            store.upsert_run(
                run_id="r4", project_id="proj-sp", board_id="b-sp", task_key="SP-4",
                task_version=1, work_type="bug", complexity="low", status="failed", sprint_id="sp-2",
            )
            store.sync_task_board_state("proj-sp", "SP-4", board_status="Готово")
            # 5) Done task on sprint-less board -> archived immediately
            store.upsert_run(
                run_id="r5", project_id="proj-no", board_id="b-no", task_key="GH-1",
                task_version=1, work_type="bug", complexity="low", status="failed",
            )
            store.sync_task_board_state("proj-no", "GH-1", board_status="closed")
            # 6) Done task from a retired/previous board after project migrated to a new board -> archived immediately
            store.upsert_run(
                run_id="r6", project_id="proj-sp", board_id="legacy-gh", task_key="GH-99",
                task_version=1, work_type="bug", complexity="low", status="failed",
            )
            store.sync_task_board_state("proj-sp", "GH-99", board_status="closed")

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[p_sp, p_no],
            )
            server = ControlHttpServer(service, tokens={"t-read": "read"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                st, default_feed = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st, 200)
                keys = {t["task_key"]: t for t in default_feed["tasks"]}
                self.assertNotIn("SP-1", keys)
                self.assertNotIn("GH-1", keys)
                self.assertNotIn("GH-99", keys)
                self.assertIn("SP-2", keys)
                self.assertEqual(keys["SP-2"]["status_group"], "problem")
                self.assertEqual(keys["SP-2"]["tracker_type"], "vibe")
                self.assertEqual(keys["SP-3"]["effective_status"], "obsolete")
                self.assertEqual(keys["SP-3"]["status_group"], "done")
                self.assertEqual(keys["SP-4"]["effective_status"], "closed_externally")
                self.assertEqual(keys["SP-4"]["status_group"], "done")
                self.assertEqual(default_feed["archived_done_count"], 3)

                st_arch, arch_feed = self._req(f"{base}/api/v1/tasks?include_archived=true", token="t-read")
                self.assertEqual(st_arch, 200)
                arch_map = {t["task_key"]: t for t in arch_feed["tasks"]}
                self.assertIn("SP-1", arch_map)
                self.assertIn("GH-1", arch_map)
                self.assertIn("GH-99", arch_map)
                self.assertEqual(arch_map["GH-1"]["status_group"], "done")
                self.assertEqual(arch_map["GH-1"]["tracker_type"], "github")
                self.assertEqual(arch_feed["archived_done_count"], 3)
            finally:
                server.stop()
                store.close()

    def test_waiting_dependency_shows_blocked_not_done_and_unblock_endpoint_requeues(self):
        from autofixer.core.models import ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.core.receipts import ReceiptStore
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            store = StateStore(root / "state.db")
            cfg = TrackerConfig(board_id="b-1", type="vibe", project="PRJ", todo="TO DO")
            prof = ProjectProfile(
                id="proj-a",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=cfg,
            )
            board = InMemoryTracker(cfg)
            board.seed(Task(board_id="b-1", key="PRJ-10", version=1, title="Waiting", description="D", status="APPROVAL"))
            receipts = ReceiptStore(root / "receipts.json")
            receipts.quarantine("PRJ-10", {"reason": "test"}, "repeated failure")
            self.assertTrue(receipts.is_quarantined("PRJ-10"))

            store.upsert_run(
                run_id="r-10", project_id="proj-a", board_id="b-1", task_key="PRJ-10",
                task_version=1, work_type="bug", complexity="low", status="approved",
                summary="Auto-routed MCP gap to PRJ-9",
            )
            store.sync_task_board_state("proj-a", "PRJ-10", board_status="APPROVAL")
            store.add_dependency(
                project_id="proj-a",
                board_id="b-1",
                blocked_key="PRJ-10",
                blocker_key="self_repair:autofixer-self:PRJ-9",
                reason="self_repair_needed",
            )

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[prof],
                receipt_stores={"proj-a": receipts},
                tracker_lookup=lambda _pid: board,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                st, feed = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st, 200)
                t10 = feed["tasks"][0]
                self.assertEqual(t10["effective_status"], "blocked")
                self.assertEqual(t10["status_group"], "problem")
                self.assertEqual(t10["blocked_by"][0]["label"], "PRJ-9")
                self.assertEqual(t10["blocked_by"][0]["badge"], "ждёт самопочинку PRJ-9")

                # Dependent task cannot be reordered above its active blocker
                st_ord_err, ord_err = self._req(
                    f"{base}/api/v1/tasks/proj-a/PRJ-10/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "top"},
                    idem="ord-err-1",
                )
                self.assertEqual(st_ord_err, 400)
                self.assertIn("PRJ-9", str(ord_err))

                # Read token cannot unblock
                st_403, _ = self._req(f"{base}/api/v1/tasks/proj-a/PRJ-10/unblock", method="POST", token="t-read", body={})
                self.assertEqual(st_403, 403)

                # Control token unblocks: clears quarantine + deps + moves card to TO DO
                st_u, ures = self._req(
                    f"{base}/api/v1/tasks/proj-a/PRJ-10/unblock",
                    method="POST",
                    token="t-ctrl",
                    body={},
                    idem="unb-1",
                )
                self.assertEqual(st_u, 200)
                self.assertTrue(ures["unblocked"])
                self.assertTrue(ures["released_quarantine"])
                self.assertEqual(ures["cleared_deps"], ["self_repair:autofixer-self:PRJ-9"])
                self.assertFalse(receipts.is_quarantined("PRJ-10"))
                self.assertEqual(store.get_internal_task("b-1", "PRJ-10")["stage"], "ready")

                st2, feed2 = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st2, 200)
                t10_after = feed2["tasks"][0]
                self.assertEqual(t10_after["effective_status"], "ready")
                self.assertEqual(t10_after["status_group"], "queued")
                self.assertEqual(t10_after["blocked_by"], [])
            finally:
                server.stop()
                store.close()

    def test_global_queue_numbering_orders_self_repair_first_without_duplicate_positions(self):
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            store = StateStore(root / "state.db")
            p_std = ProjectProfile(
                id="proj-std",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=TrackerConfig(board_id="b-std", type="vibe", project="STD"),
            )
            p_sr = ProjectProfile(
                id="autofixer-self",
                mode="self_repair",
                repos={"core": RepoConfig(alias="core", path=repo)},
                tracker=TrackerConfig(board_id="b-sr", type="vibe", project="SR"),
            )
            store.replace_board_queue_items("b-std", [{"task_key": "STD-1", "title": "Standard", "status": "TO DO"}])
            store.replace_board_queue_items("b-sr", [{"task_key": "SR-1", "title": "Self repair", "status": "TO DO"}])
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[p_std, p_sr],
            )
            server = ControlHttpServer(service, tokens={"t-read": "read"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # Global "all projects" feed numbers sequentially: #1 self-repair, #2 standard
                st, all_feed = self._req(f"{base}/api/v1/tasks?status_group=queued", token="t-read")
                self.assertEqual(st, 200)
                self.assertEqual(
                    [(t["task_key"], t["queue_position"]) for t in all_feed["tasks"]],
                    [("SR-1", 1), ("STD-1", 2)],
                )
                # Filtered to proj-std shows per-board #1
                st_p, std_feed = self._req(f"{base}/api/v1/tasks?project_id=proj-std&status_group=queued", token="t-read")
                self.assertEqual(st_p, 200)
                self.assertEqual(
                    [(t["task_key"], t["queue_position"]) for t in std_feed["tasks"]],
                    [("STD-1", 1)],
                )
            finally:
                server.stop()
                store.close()

    def test_unrun_task_dialogs_and_telegram_mini_app_auth(self):
        import hashlib
        import hmac
        import time
        import urllib.parse
        from autofixer.core.models import BudgetPolicy, ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import ProviderResult
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
        from autofixer.trackers.base import InMemoryTracker

        class _FakeProvider:
            def __init__(self, tier: TierSpec):
                self.tier = tier

            def structured(self, prompt: str, schema: dict) -> ProviderResult:
                return ProviderResult(
                    reply={"reply": "Задача ждёт в очереди без прогонов."},
                    metadata={"model": self.tier.model, "provider": self.tier.provider},
                    input_tokens=80,
                    output_tokens=40,
                )

        def _sign_init_data(bot_token: str, user_id: int, auth_date: int) -> str:
            params = {
                "auth_date": str(auth_date),
                "query_id": "AAEAAAE",
                "user": json.dumps({"id": user_id, "first_name": "Op", "username": "op"}, separators=(",", ":")),
            }
            check_str = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
            secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
            sig = hmac.new(secret, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
            params["hash"] = sig
            return urllib.parse.urlencode(params)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            store = StateStore(root / "state.db")
            prof = ProjectProfile(
                id="proj-u",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=TrackerConfig(board_id="b-u", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                models=ModelPolicy(worker="cheap", reviewer="cheap", fast="cheap"),
                budgets=BudgetPolicy(),
            )
            tracker = InMemoryTracker(prof.tracker)
            tracker.seed(Task(board_id="b-u", key="U-1", version=1, title="Queued task", description="desc", status="TO DO"))
            store.replace_board_queue_items("b-u", [{"task_key": "U-1", "title": "Queued task", "status": "TO DO"}])

            cat = ModelCatalog(
                tiers={"cheap": TierSpec(name="cheap", provider="mock", model="m1", cost_per_1k_input_usd=0.001, cost_per_1k_output_usd=0.002)},
                network=NetworkConfig(),
            )
            budgets = BudgetManager(store)
            router = ModelRouter(cat, lambda tier: _FakeProvider(tier), budgets=budgets)

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=budgets,
                profiles=[prof],
                router=router,
            )

            # 1) Unconfigured server fails closed on /api/v1/auth/telegram
            srv_no_tg = ControlHttpServer(service, tokens={"t-ctrl": "control"}, host="127.0.0.1", port=0)
            h0, p0 = srv_no_tg.start_background()
            try:
                st_off, _ = self._req(f"http://{h0}:{p0}/api/v1/auth/telegram", method="POST", body={"init_data": "anything"})
                self.assertEqual(st_off, 403)
            finally:
                srv_no_tg.stop()

            # 2) Configured server verifies HMAC, freshness, allowlist, and supports unrun task dialogs
            bot_tok = "123456:TEST_BOT_TOKEN_FOR_UNIT_TEST"
            server = ControlHttpServer(
                service,
                tokens={"t-read": "read", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
                telegram_bot_token=bot_tok,
                telegram_allowed_users={"4242"},
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                now_i = int(time.time())
                # Bad signature -> 401
                bad_init = _sign_init_data("wrong-token", 4242, now_i)
                st_bad, _ = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": bad_init})
                self.assertEqual(st_bad, 401)

                # Expired auth_date (> 24h default) -> 401 with age detail
                exp_init = _sign_init_data(bot_tok, 4242, now_i - 90000)
                st_exp, exp_res = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": exp_init})
                self.assertEqual(st_exp, 401)
                self.assertIn("expired initData auth_date", exp_res["detail"])
                self.assertIn("age=", exp_res["detail"])

                # Future auth_date (> 300s skew) -> 401
                fut_init = _sign_init_data(bot_tok, 4242, now_i + 600)
                st_fut, fut_res = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": fut_init})
                self.assertEqual(st_fut, 401)
                self.assertIn("future initData auth_date", fut_res["detail"])

                # Minimized/reloaded mobile Mini App (2h old) succeeds under default 24h window
                reopen_init = _sign_init_data(bot_tok, 4242, now_i - 7200)
                st_reopen, reopen_res = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": reopen_init})
                self.assertEqual(st_reopen, 200)
                self.assertTrue(reopen_res["token"])

                # Chunked POST without Content-Length is decoded properly
                import http.client
                conn = http.client.HTTPConnection(host, port, timeout=5)
                conn.putrequest("POST", "/api/v1/auth/telegram")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                chunk_payload = json.dumps({"init_data": reopen_init}).encode("utf-8")
                conn.send(f"{len(chunk_payload):x}\r\n".encode("ascii") + chunk_payload + b"\r\n0\r\n\r\n")
                chunk_resp = conn.getresponse()
                chunk_body = json.loads(chunk_resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(chunk_resp.status, 200)
                self.assertTrue(chunk_body["token"])

                # Explicit shorter telegram_auth_max_age is still enforced
                srv_short = ControlHttpServer(
                    service,
                    tokens={"t-ctrl": "control"},
                    host="127.0.0.1",
                    port=0,
                    telegram_bot_token=bot_tok,
                    telegram_allowed_users={"4242"},
                    telegram_auth_max_age=3600,
                )
                hs, ps = srv_short.start_background()
                try:
                    st_short, _ = self._req(
                        f"http://{hs}:{ps}/api/v1/auth/telegram",
                        method="POST",
                        body={"init_data": reopen_init},
                    )
                    self.assertEqual(st_short, 401)
                finally:
                    srv_short.stop()

                # Valid signature but unauthorized user -> 403
                unauth_init = _sign_init_data(bot_tok, 9999, now_i)
                st_unauth, _ = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": unauth_init})
                self.assertEqual(st_unauth, 403)

                # Valid allowlisted user -> 200 + control session token
                ok_init = _sign_init_data(bot_tok, 4242, now_i)
                st_ok, auth_res = self._req(f"{base}/api/v1/auth/telegram", method="POST", body={"init_data": ok_init})
                self.assertEqual(st_ok, 200)
                tg_tok = auth_res["token"]
                self.assertTrue(tg_tok)
                self.assertEqual(auth_res["user"]["id"], "4242")

                # Session token works for read and control endpoints, including unrun task dialogs
                st_m0, m0 = self._req(f"{base}/api/v1/tasks/proj-u/U-1/messages", token=tg_tok)
                self.assertEqual(st_m0, 200)
                self.assertEqual(m0["messages"], [])

                st_chat, chat_res = self._req(
                    f"{base}/api/v1/tasks/proj-u/U-1/messages",
                    method="POST",
                    token=tg_tok,
                    body={"mode": "chat", "text": "Что это за задача?"},
                    idem="unrun-chat-1",
                )
                self.assertEqual(st_chat, 200)
                self.assertIn("очереди", chat_res["reply"]["content"])
                self.assertEqual(len(chat_res["messages"]), 2)
            finally:
                server.stop()
                store.close()

    def test_persistent_telegram_sessions_cookies_csrf_restart_and_revocation(self):
        import hashlib
        import http.client
        import hmac
        import io
        from contextlib import redirect_stdout
        from autofixer import cli as autofixer_cli

        def _sign_init_data(bot_token: str, user_id: int, auth_date: int) -> str:
            pairs = {
                "auth_date": str(auth_date),
                "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
                "user": json.dumps({"id": user_id, "first_name": "Op", "username": "op"}, separators=(",", ":")),
            }
            check_str = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
            secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
            sig = hmac.new(secret, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
            pairs["hash"] = sig
            return urllib.parse.urlencode(pairs)

        def _raw_http(host: str, port: int, method: str, path: str, *, headers: dict[str, str] | None = None, body: bytes | None = None):
            conn = http.client.HTTPConnection(host, port, timeout=5)
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            hdrs = dict(resp.getheaders())
            set_cookies = resp.headers.get_all("Set-Cookie") or []
            status = resp.status
            conn.close()
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return status, parsed, hdrs, set_cookies

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "state.db"
            store = StateStore(db_path)
            bot_tok = "123456:PERSISTENT_SESSION_TEST_TOKEN"

            # 1) Store-level sliding TTL throttle and pruning verification
            t0 = 1_700_000_000.0
            store.create_web_session(
                token_hash="expired_hash",
                user_id="4242",
                actor="tgapp:4242",
                scope="control",
                now_ts=t0 - 200,
                expires_at=t0 - 10,
            )
            store.create_web_session(
                token_hash="active_hash",
                user_id="4242",
                actor="tgapp:4242",
                scope="control",
                now_ts=t0,
                expires_at=t0 + 3600,
            )
            self.assertIsNone(store.get_active_web_session("expired_hash", now_ts=t0))
            self.assertFalse(store.touch_web_session("active_hash", now_ts=t0 + 60, expires_at=t0 + 3660))
            self.assertTrue(store.touch_web_session("active_hash", now_ts=t0 + 305, expires_at=t0 + 3905))
            touched = store.get_active_web_session("active_hash", now_ts=t0 + 305)
            self.assertIsNotNone(touched)
            self.assertEqual(int(touched["expires_at"]), int(t0 + 3905))
            store.revoke_web_session("active_hash", now_ts=t0 + 310)
            self.assertIsNone(store.get_active_web_session("active_hash", now_ts=t0 + 310))

            # 2) Server #1 issues persistent session + HttpOnly/Secure cookie under X-Forwarded-Proto: https
            service1 = ControlService(store=store, journal=EventJournal(store, component="control"), budgets=BudgetManager(store))
            srv1 = ControlHttpServer(
                service1,
                tokens={"t-read": "read", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
                telegram_bot_token=bot_tok,
                telegram_allowed_users={"4242", "5555"},
            )
            h1, p1 = srv1.start_background()
            try:
                st_oas, oas = self._req(f"http://{h1}:{p1}/openapi.json")
                self.assertEqual(st_oas, 200)
                self.assertIn("/api/v1/auth/session", oas["paths"])
                self.assertIn("/api/v1/auth/logout", oas["paths"])
                self.assertIn("/api/v1/auth/sessions/revoke", oas["paths"])

                now_i = int(time.time())
                init1 = _sign_init_data(bot_tok, 4242, now_i)
                st_auth, auth_body, _, cookies = _raw_http(
                    h1,
                    p1,
                    "POST",
                    "/api/v1/auth/telegram",
                    headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https"},
                    body=json.dumps({"init_data": init1}).encode("utf-8"),
                )
                self.assertEqual(st_auth, 200)
                raw_tok = auth_body["token"]
                self.assertEqual(len(cookies), 1)
                self.assertIn(f"autofixer_tg_session={raw_tok}", cookies[0])
                self.assertIn("HttpOnly", cookies[0])
                self.assertIn("SameSite=Lax", cookies[0])
                self.assertIn("Secure", cookies[0])
                self.assertIn("Max-Age=2592000", cookies[0])

                # Raw token MUST NOT be stored in plaintext in SQLite
                rows = store._conn.execute("SELECT token_hash, user_id FROM web_sessions WHERE revoked_at IS NULL").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertNotEqual(rows[0]["token_hash"], raw_tok)
                self.assertEqual(rows[0]["token_hash"], hashlib.sha256(raw_tok.encode("utf-8")).hexdigest())

                # Issue second user session for later revocation tests
                init2 = _sign_init_data(bot_tok, 5555, now_i)
                st_auth2, auth_body2, _, _ = _raw_http(
                    h1,
                    p1,
                    "POST",
                    "/api/v1/auth/telegram",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"init_data": init2}).encode("utf-8"),
                )
                self.assertEqual(st_auth2, 200)
                raw_tok2 = auth_body2["token"]
            finally:
                srv1.stop()
                store.close()

            # 3) Server #2 restarts from the SAME state.db -> cookie & Bearer survive restart!
            store2 = StateStore(db_path)
            service2 = ControlService(store=store2, journal=EventJournal(store2, component="control"), budgets=BudgetManager(store2))
            srv2 = ControlHttpServer(
                service2,
                tokens={"t-read": "read", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
                telegram_bot_token=bot_tok,
                telegram_allowed_users={"4242", "5555"},
            )
            h2, p2 = srv2.start_background()
            try:
                cookie_hdr = f"autofixer_tg_session={raw_tok}"
                st_sess, sess_body, _, sess_cookies = _raw_http(
                    h2,
                    p2,
                    "GET",
                    "/api/v1/auth/session",
                    headers={"Cookie": cookie_hdr},
                )
                self.assertEqual(st_sess, 200)
                self.assertTrue(sess_body["authenticated"])
                self.assertEqual(sess_body["user_id"], "4242")
                self.assertEqual(len(sess_cookies), 1)

                # Cookie works for normal GET and SSE
                st_st, _ = self._req(f"http://{h2}:{p2}/api/v1/status", token=raw_tok)
                self.assertEqual(st_st, 200)
                st_ck_get, _, _, _ = _raw_http(h2, p2, "GET", "/api/v1/status", headers={"Cookie": cookie_hdr})
                self.assertEqual(st_ck_get, 200)

                # Cross-site cookie-only POST rejected with 403 (mismatched Origin or non-JSON Content-Type)
                st_csrf1, _, _, _ = _raw_http(
                    h2,
                    p2,
                    "POST",
                    "/api/v1/control/pause",
                    headers={
                        "Cookie": cookie_hdr,
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                    body=b"{}",
                )
                self.assertEqual(st_csrf1, 403)
                st_csrf2, _, _, _ = _raw_http(
                    h2,
                    p2,
                    "POST",
                    "/api/v1/control/pause",
                    headers={
                        "Cookie": cookie_hdr,
                        "Content-Type": "text/plain",
                    },
                    body=b"pause",
                )
                self.assertEqual(st_csrf2, 403)

                # Same-origin JSON cookie-only POST succeeds
                st_ok_post, _, _, _ = _raw_http(
                    h2,
                    p2,
                    "POST",
                    "/api/v1/control/pause",
                    headers={
                        "Cookie": cookie_hdr,
                        "Host": f"{h2}:{p2}",
                        "Origin": f"http://{h2}:{p2}",
                        "Content-Type": "application/json",
                    },
                    body=json.dumps({"reason": "cookie-test"}).encode("utf-8"),
                )
                self.assertEqual(st_ok_post, 200)

                # Read token cannot call /api/v1/auth/sessions/revoke
                st_rev_ro, _ = self._req(
                    f"http://{h2}:{p2}/api/v1/auth/sessions/revoke",
                    method="POST",
                    token="t-read",
                    body={},
                )
                self.assertEqual(st_rev_ro, 403)

                # Control token can revoke all sessions for a specific user
                init_tmp = _sign_init_data(bot_tok, 4242, int(time.time()))
                st_tmp, tmp_body, _, _ = _raw_http(
                    h2,
                    p2,
                    "POST",
                    "/api/v1/auth/telegram",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"init_data": init_tmp}).encode("utf-8"),
                )
                self.assertEqual(st_tmp, 200)
                tmp_tok = tmp_body["token"]
                st_rev_ok, rev_body = self._req(
                    f"http://{h2}:{p2}/api/v1/auth/sessions/revoke",
                    method="POST",
                    token="t-ctrl",
                    body={"user_id": "4242"},
                )
                self.assertEqual(st_rev_ok, 200)
                self.assertEqual(rev_body["revoked_count"], 2)
                st_tmp_after, _ = self._req(f"http://{h2}:{p2}/api/v1/auth/session", token=tmp_tok)
                self.assertEqual(st_tmp_after, 401)
                # Re-issue user 4242 session for logout test below
                st_re, re_body, _, _ = _raw_http(
                    h2,
                    p2,
                    "POST",
                    "/api/v1/auth/telegram",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"init_data": init_tmp}).encode("utf-8"),
                )
                self.assertEqual(st_re, 200)
                cookie_hdr = f"autofixer_tg_session={re_body['token']}"

                # Logout revokes current session, drains JSON body on keep-alive, and clears cookie
                ka_conn = http.client.HTTPConnection(h2, p2, timeout=5)
                ka_conn.request(
                    "POST",
                    "/api/v1/auth/logout",
                    body=b"{}",
                    headers={
                        "Cookie": cookie_hdr,
                        "Host": f"{h2}:{p2}",
                        "Origin": f"http://{h2}:{p2}",
                        "Content-Type": "application/json",
                    },
                )
                ka_resp1 = ka_conn.getresponse()
                out_body = json.loads(ka_resp1.read().decode("utf-8"))
                out_cookies = ka_resp1.headers.get_all("Set-Cookie") or []
                self.assertEqual(ka_resp1.status, 200)
                self.assertTrue(out_body["revoked"])
                self.assertIn("Max-Age=0", out_cookies[0])

                # Next request on SAME keep-alive connection MUST return 401 (no unread body desync / 501)
                ka_conn.request("GET", "/api/v1/auth/session", headers={"Cookie": cookie_hdr})
                ka_resp2 = ka_conn.getresponse()
                ka_resp2.read()
                self.assertEqual(ka_resp2.status, 401)
                ka_conn.close()
                # User 5555 session is still active
                st_u2, _ = self._req(f"http://{h2}:{p2}/api/v1/auth/session", token=raw_tok2)
                self.assertEqual(st_u2, 200)
            finally:
                srv2.stop()
                store2.close()

            # 4) Live allowlist removal immediately invalidates active session for user 5555
            store3 = StateStore(db_path)
            service3 = ControlService(store=store3, journal=EventJournal(store3, component="control"), budgets=BudgetManager(store3))
            srv3 = ControlHttpServer(
                service3,
                tokens={"t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
                telegram_bot_token=bot_tok,
                telegram_allowed_users={"4242"},  # 5555 removed
            )
            h3, p3 = srv3.start_background()
            try:
                st_removed, _ = self._req(f"http://{h3}:{p3}/api/v1/auth/session", token=raw_tok2)
                self.assertEqual(st_removed, 401)
            finally:
                srv3.stop()
                store3.close()

            # 5) Offline CLI `autofixer revoke-sessions` revokes remaining active session in SQLite
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = autofixer_cli.main(["revoke-sessions", "--state-dir", str(root), "--user-id", "5555"])
            self.assertEqual(rc, 0)
            cli_out = json.loads(buf.getvalue())
            self.assertTrue(cli_out["ok"])
            self.assertEqual(cli_out["revoked_count"], 1)

            store4 = StateStore(db_path)
            try:
                self.assertIsNone(
                    store4.get_active_web_session(
                        hashlib.sha256(raw_tok2.encode("utf-8")).hexdigest(),
                        now_ts=time.time(),
                    )
                )
            finally:
                store4.close()

    def test_analyzer_first_intake_routing_dry_run_and_approval_override(self):
        from autofixer.cli import make_intake_handler
        from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import FakeProvider
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_a = root / "billing"
            repo_b = root / "auth"
            repo_a.mkdir()
            repo_b.mkdir()
            (repo_a / "README.md").write_text("# Billing\nInvoice calculation.", encoding="utf-8")
            (repo_b / "README.md").write_text("# Auth\nLogin and OAuth tokens.", encoding="utf-8")
            store = StateStore(root / "state.db")

            mp = ModelPolicy(worker="fast", reviewer="fast", fast="fast")
            p_a = ProjectProfile(
                id="proj-a",
                repos={"app": RepoConfig(alias="app", path=repo_a)},
                tracker=TrackerConfig(board_id="b-a", type="memory", todo="TO DO", labels=("billing",)),
                models=mp,
            )
            p_b = ProjectProfile(
                id="proj-b",
                repos={"app": RepoConfig(alias="app", path=repo_b)},
                tracker=TrackerConfig(board_id="b-b", type="memory", todo="TO DO", labels=("auth",)),
                models=mp,
            )
            tr_a = InMemoryTracker(p_a.tracker)
            tr_b = InMemoryTracker(p_b.tracker)

            cat = ModelCatalog(network=NetworkConfig(), tiers={"fast": TierSpec("fast", "fake", "m-fast")})

            def factory(_tier):
                def handle(prompt: str, schema: dict):
                    low = prompt.lower()
                    if "intent: ticket|idea|ambiguous" in low:
                        msg = prompt.split("Message:\n", 1)[-1].lower()
                        if "invoice" in msg:
                            return {"text": "intent: ticket\nproject: proj-a\ntype: bug\nconfidence: 0.93\nreason: Относится к биллингу"}
                        if "someday" in msg:
                            return {"text": "intent: idea\nproject: proj-a\ntype: feature\nconfidence: 0.89\nreason: Сырая идея на будущее"}
                        return {"text": "intent: ambiguous\nproject: proj-a\ntype: bug\nconfidence: 0.41\nreason: Непонятно, к какому проекту относится"}
                    msg_raw = prompt.split("Message:\n", 1)[-1].strip()
                    return {"text": f"TITLE: {msg_raw[:60]}\nTYPE: bug\n---\n{msg_raw}"}

                return FakeProvider(handle)

            router = ModelRouter(cat, factory)
            intake_handler = make_intake_handler([p_a, p_b], {"b-a": tr_a, "b-b": tr_b}, router=router)
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[p_a, p_b],
                intake_handler=intake_handler,
                router=router,
            )
            server = ControlHttpServer(
                service,
                tokens={"t-read": "read", "t-in": "intake", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # 1. Read token cannot invoke intake -> 403
                st_403, _ = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-read",
                    body={"source": "web-ui", "text": "Fix invoice bug", "create_ticket": True},
                )
                self.assertEqual(st_403, 403)

                # 2. Raw secret rejected with 400 before LLM/tracker calls
                st_sec, _ = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Token ghp_123456789012345678901234567890123456", "create_ticket": True},
                )
                self.assertEqual(st_sec, 400)
                self.assertEqual(store.list_ideas(), [])

                # 3. Dry-run preview returns analysis + draft without mutating state
                st_dry, dry = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Fix invoice rounding", "dry_run": True, "auto_intent": True},
                )
                self.assertEqual(st_dry, 200)
                self.assertTrue(dry["analyzed"])
                self.assertEqual(dry["action"], "ticket_created")
                self.assertEqual(dry["project_id"], "proj-a")
                self.assertEqual(store.list_ideas(), [])
                self.assertEqual(tr_a.list_pending(), [])

                # 4. High-confidence ticket auto-routes, creates ticket, and appears in queued feed immediately
                st_t, t_res = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Fix invoice rounding", "create_ticket": True, "auto_intent": True},
                    idem="in-t1",
                )
                self.assertEqual(st_t, 200)
                self.assertEqual(t_res["action"], "ticket_created")
                self.assertTrue(t_res["routed_automatically"])
                self.assertEqual(t_res["project_id"], "proj-a")
                tk = t_res["ticket_key"]
                self.assertTrue(tk)
                st_feed, feed = self._req(f"{base}/api/v1/tasks?status_group=queued", token="t-read")
                self.assertEqual(st_feed, 200)
                self.assertIn(tk, [x["task_key"] for x in feed["tasks"]])

                # 5. High-confidence idea saves to inbox without creating board ticket
                st_i, i_res = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Maybe someday export to CSV", "create_ticket": True, "auto_intent": True},
                    idem="in-i1",
                )
                self.assertEqual(st_i, 200)
                self.assertEqual(i_res["action"], "saved_idea")
                self.assertTrue(i_res["routed_automatically"])
                self.assertEqual(i_res["idea"]["ticket_key"], "")

                # 6. Ambiguous intake creates pending intake_routing approval, then override approves into proj-b
                st_amb, amb = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Something behaves strangely", "create_ticket": True, "auto_intent": True},
                    idem="in-a1",
                )
                self.assertEqual(st_amb, 200)
                self.assertEqual(amb["action"], "needs_clarification")
                ap_id = amb["pending_approval_id"]
                self.assertTrue(ap_id)

                st_ap, ap_res = self._req(
                    f"{base}/api/v1/approvals/{ap_id}/approve",
                    method="POST",
                    token="t-ctrl",
                    body={"project_id": "proj-b"},
                    idem="ap-ov-1",
                )
                self.assertEqual(st_ap, 200)
                self.assertEqual(ap_res["action"], "ticket_created")
                self.assertEqual(ap_res["project_id"], "proj-b")
                self.assertTrue(ap_res["ticket_key"])
                self.assertEqual(len(tr_b.list_pending()), 1)

                # 7. Rejecting intake_routing keeps idea in inbox without creating a board ticket
                st_amb2, amb2 = self._req(
                    f"{base}/api/v1/intake",
                    method="POST",
                    token="t-in",
                    body={"source": "web-ui", "text": "Another unclear note", "create_ticket": True, "auto_intent": True},
                    idem="in-a2",
                )
                self.assertEqual(st_amb2, 200)
                st_rej, rej_res = self._req(
                    f"{base}/api/v1/approvals/{amb2['pending_approval_id']}/reject",
                    method="POST",
                    token="t-ctrl",
                    body={},
                    idem="ap-rej-1",
                )
                self.assertEqual(st_rej, 200)
                self.assertEqual(rej_res["action"], "saved_idea")
                self.assertTrue(rej_res["kept_in_inbox"])
                self.assertEqual(len(tr_b.list_pending()), 1)
            finally:
                server.stop()
                store.close()

    def test_panel_global_dialog_messages_session_metering_and_cost_isolation(self):
        from autofixer.control.dialog_usage import session_marker
        from autofixer.core.models import BudgetPolicy, DeliveryPolicy, ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)

            prof = ProjectProfile(
                id="proj-a",
                mode="auto_bugfix",
                tracker=TrackerConfig(board_id="b-a", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                repos={"app": RepoConfig(alias="app", path=repo_dir, base="main", delivery=DeliveryPolicy(mode="local_branch"))},
                models=ModelPolicy(),
                budgets=BudgetPolicy(daily_cost_usd=50.0, daily_tokens=500_000),
            )
            store.upsert_run(
                run_id="r-p1", project_id="proj-a", board_id="b-a", task_key="TASK-1",
                task_version=1, status="failed", cost_usd=0.4, tokens_used=800,
                task_title="Worker timeout",
            )

            seen_prompts: list[str] = []

            class _FakeRouter:
                class _Catalog:
                    tiers = {"triage": type("T", (), {"name": "triage", "model": "mock-fast-v1", "provider": "mock", "cost_per_1k_input_usd": 0.001, "cost_per_1k_output_usd": 0.002})()}
                catalog = _Catalog()

                def invoke(self, *, project_id, run_id, tier, budget_policy, prompt, schema, allow_project_paused=False, stage=""):
                    seen_prompts.append(prompt)
                    budgets.record_usage(project_id, run_id, 600, 0.02, model="mock-fast-v1", provider="mock", tier="triage", stage=stage)
                    return type("R", (), {"reply": {"reply": "Панель в норме, внимание нужно TASK-1"}})(), 0.02

            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof],
                router=_FakeRouter(),
                usage_home=fake_home,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # OpenAPI exposes /api/v1/panel/messages
                st_spec, spec = self._req(f"{base}/openapi.json")
                self.assertEqual(st_spec, 200)
                self.assertIn("/api/v1/panel/messages", spec["paths"])

                # Read scope cannot post panel messages or register panel session
                st_403_msg, _ = self._req(
                    f"{base}/api/v1/panel/messages", method="POST", token="t-read",
                    body={"mode": "note", "text": "nope"},
                )
                self.assertEqual(st_403_msg, 403)
                st_403_sess, _ = self._req(
                    f"{base}/api/v1/dialog-sessions", method="POST", token="t-read",
                    body={"scope": "panel", "agent_key": "codex"},
                )
                self.assertEqual(st_403_sess, 403)

                # Secret-bearing panel message is rejected without persistence
                st_sec, _ = self._req(
                    f"{base}/api/v1/panel/messages", method="POST", token="t-ctrl",
                    body={"mode": "note", "text": "Key ghp_1234567890abcdef1234567890abcdef1234"},
                )
                self.assertEqual(st_sec, 400)

                # Note (PII redacted) + AI chat (panel-wide prompt) + intake (unscoped)
                st_note, note_res = self._req(
                    f"{base}/api/v1/panel/messages", method="POST", token="t-ctrl",
                    body={"mode": "note", "text": "Check owner user@example.com"}, idem="p-note-1",
                )
                self.assertEqual(st_note, 200)
                self.assertNotIn("user@example.com", note_res["message"]["content"])

                st_chat, chat_res = self._req(
                    f"{base}/api/v1/panel/messages", method="POST", token="t-ctrl",
                    body={"mode": "chat", "text": "Что сейчас требует внимания?"}, idem="p-chat-1",
                )
                self.assertEqual(st_chat, 200)
                self.assertEqual(chat_res["reply"]["role"], "assistant")
                self.assertEqual(len(seen_prompts), 1)
                self.assertIn("proj-a", seen_prompts[0])
                self.assertIn("TASK-1", seen_prompts[0])

                st_in, in_res = self._req(
                    f"{base}/api/v1/panel/messages", method="POST", token="t-ctrl",
                    body={"mode": "intake", "text": "Add dark contrast theme"}, idem="p-in-1",
                )
                self.assertEqual(st_in, 200)
                self.assertTrue(in_res["intake"].get("idea"))

                # Panel thread isolated from proj-a messages; status reports panel_messages_count
                st_plist, plist = self._req(f"{base}/api/v1/panel/messages", token="t-read")
                self.assertEqual(st_plist, 200)
                self.assertEqual(len(plist["messages"]), 4)
                st_proj_msgs, proj_msgs = self._req(f"{base}/api/v1/projects/proj-a/messages", token="t-read")
                self.assertEqual(st_proj_msgs, 200)
                self.assertEqual(proj_msgs["messages"], [])
                st_st, status_data = self._req(f"{base}/api/v1/status", token="t-read")
                self.assertEqual(st_st, 200)
                self.assertEqual(status_data["panel_messages_count"], 4)

                # Panel interactive session registers without project profile and meters spend cleanly
                st_reg, reg = self._req(
                    f"{base}/api/v1/dialog-sessions", method="POST", token="t-ctrl",
                    body={"scope": "panel", "agent_key": "codex", "terminal_id": "t-panel"}, idem="p-sess-1",
                )
                self.assertEqual(st_reg, 200)
                sid = reg["session"]["session_id"]
                self.assertEqual(reg["session"]["project_id"], "__panel__")
                self.assertEqual(reg["session"]["task_key"], "")
                self.assertEqual(reg["session"]["workspace_root"], reg["autofixer_root"])
                self.assertEqual(reg["marker"], session_marker(sid))

                rf = fake_home / ".codex/sessions/2026/12/28/rollout-panel.jsonl"
                rf.parent.mkdir(parents=True, exist_ok=True)
                rf.write_text(
                    "\n".join(
                        [
                            json.dumps({"type": "user", "payload": {"text": f"panel ctx {reg['marker']}"}}),
                            json.dumps(
                                {
                                    "type": "token_usage_record",
                                    "payload": {
                                        "response_id": "resp-p1",
                                        "model": "gpt-6-codex",
                                        "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 200},
                                    },
                                }
                            ),
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                st_sy, sy = self._req(f"{base}/api/v1/dialog-sessions/{sid}/sync", method="POST", token="t-ctrl", body={})
                self.assertEqual(st_sy, 200)
                self.assertEqual(sy["delta"]["tokens"], 1200)

                # Costs attribute panel spend under __panel__ / (panel dialog) without altering proj-a or tasks_count
                st_c, costs = self._req(f"{base}/api/v1/costs?period=7d", token="t-read")
                self.assertEqual(st_c, 200)
                self.assertEqual(costs["totals"]["tasks_count"], 0)
                by_task_keys = {(x["project_id"], x["task_key"]) for x in costs["by_task"]}
                self.assertIn(("__panel__", "(panel dialog)"), by_task_keys)
                by_proj_ids = {x["project_id"] for x in costs["by_project"]}
                self.assertIn("__panel__", by_proj_ids)
                self.assertNotIn("proj-a", by_proj_ids)
            finally:
                server.stop()
                store.close()

    def test_runtime_deploy_status_and_control_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            calls: list[tuple[bool, str]] = []

            def _deploy_handler(dry_run: bool, actor: str) -> dict:
                calls.append((dry_run, actor))
                return {
                    "ok": True,
                    "deployed": not dry_run,
                    "status": "dry_run" if dry_run else "scheduled_restart",
                    "previous_sha": "aaa1111",
                    "target_sha": "bbb2222",
                    "update_available": True,
                }

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                runtime_deploy_handler=_deploy_handler,
                runtime_deploy_status_handler=lambda: {
                    "enabled": True,
                    "runtime_dir": str(root / "runtime"),
                    "current_sha": "aaa1111",
                    "last_status": "deployed",
                },
            )
            server = ControlHttpServer(
                service,
                tokens={"t-read": "read", "t-intake": "intake", "t-ctrl": "control"},
                host="127.0.0.1",
                port=0,
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                st_spec, spec = self._req(f"{base}/openapi.json")
                self.assertEqual(st_spec, 200)
                self.assertIn("/api/v1/runtime/deploy", spec["paths"])

                st_s, status = self._req(f"{base}/api/v1/status", token="t-read")
                self.assertEqual(st_s, 200)
                self.assertTrue(status["runtime_deploy"]["enabled"])
                self.assertEqual(status["runtime_deploy"]["current_sha"], "aaa1111")

                # Read and intake tokens are forbidden
                st_f1, _ = self._req(f"{base}/api/v1/runtime/deploy", method="POST", token="t-read", body={"dry_run": True})
                st_f2, _ = self._req(f"{base}/api/v1/runtime/deploy", method="POST", token="t-intake", body={"dry_run": True})
                self.assertEqual(st_f1, 403)
                self.assertEqual(st_f2, 403)
                self.assertEqual(calls, [])

                # Control token dry_run + idempotent live deploy
                st_d, d = self._req(
                    f"{base}/api/v1/runtime/deploy",
                    method="POST",
                    token="t-ctrl",
                    body={"dry_run": True},
                    idem="dep-dry-1",
                )
                self.assertEqual(st_d, 200)
                self.assertEqual(d["status"], "dry_run")
                self.assertEqual(calls, [(True, "http:control")])

                st_a1, a1 = self._req(
                    f"{base}/api/v1/runtime/deploy",
                    method="POST",
                    token="t-ctrl",
                    body={"dry_run": False},
                    idem="dep-apply-1",
                )
                st_a2, a2 = self._req(
                    f"{base}/api/v1/runtime/deploy",
                    method="POST",
                    token="t-ctrl",
                    body={"dry_run": False},
                    idem="dep-apply-1",
                )
                self.assertEqual(st_a1, 200)
                self.assertEqual(st_a2, 200)
                self.assertEqual(a1, a2)
                self.assertEqual(len(calls), 2)
            finally:
                server.stop()
                store.close()

    def test_stats_endpoint_parity_with_costs_and_task_duration_fields(self):
        from autofixer.core.models import BudgetPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof_a = ProjectProfile(
                id="proj-a",
                tracker=TrackerConfig(board_id="b-a", type="memory"),
                repos={"app": RepoConfig(alias="app", path=Path(tmp) / "a", base="main")},
                budgets=BudgetPolicy(daily_cost_usd=40.0),
            )
            prof_b = ProjectProfile(
                id="proj-b",
                tracker=TrackerConfig(board_id="b-b", type="memory"),
                repos={"app": RepoConfig(alias="app", path=Path(tmp) / "b", base="main")},
                budgets=BudgetPolicy(daily_cost_usd=20.0),
            )
            store.upsert_run(
                run_id="r-st-1", project_id="proj-a", board_id="b-a", task_key="A-1", task_version=1,
                work_type="bug", complexity="medium", status="merged", task_title="Fix timeout",
                tokens_used=1200, cost_usd=1.25, duration_seconds_delta=150.0,
            )
            budgets.record_usage(
                "proj-a", "r-st-1", 1200, 1.25,
                model="model-strong", provider="prov", tier="high", stage="edit",
                input_tokens=900, output_tokens=300, duration_ms=14500,
            )
            store.upsert_run(
                run_id="r-st-2", project_id="proj-b", board_id="b-b", task_key="B-1", task_version=1,
                work_type="chore", complexity="low", status="failed", task_title="Lint fix",
                tokens_used=400, cost_usd=0.25, duration_seconds_delta=45.0,
            )
            budgets.record_usage(
                "proj-b", "r-st-2", 400, 0.25,
                model="model-fast", provider="prov", tier="low", stage="triage",
                input_tokens=300, output_tokens=100, duration_ms=2500,
            )

            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof_a, prof_b])
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # OpenAPI exposes both /api/v1/stats and /api/v1/costs
                st_oa, oa = self._req(f"{base}/openapi.json")
                self.assertEqual(st_oa, 200)
                self.assertIn("/api/v1/stats", oa["paths"])
                self.assertIn("/api/v1/costs", oa["paths"])

                # Auth required
                st_unauth, _ = self._req(f"{base}/api/v1/stats?period=7d")
                self.assertEqual(st_unauth, 401)

                # Parity between /api/v1/stats and /api/v1/costs
                st_s, stats = self._req(f"{base}/api/v1/stats?period=7d", token="t-read")
                st_c, costs = self._req(f"{base}/api/v1/costs?period=7d", token="t-read")
                self.assertEqual(st_s, 200)
                self.assertEqual(st_c, 200)
                self.assertEqual(stats, costs)

                self.assertAlmostEqual(stats["totals"]["cost_usd"], 1.50, places=6)
                self.assertAlmostEqual(stats["totals"]["duration_seconds"], 195.0, places=1)
                self.assertAlmostEqual(stats["totals"]["avg_cost_per_task_usd"], 0.75, places=6)
                self.assertAlmostEqual(stats["totals"]["avg_duration_per_task_seconds"], 97.5, places=1)
                self.assertAlmostEqual(stats["totals"]["success_rate_pct"], 50.0, places=1)
                self.assertEqual({s["status"] for s in stats["by_status"]}, {"merged", "failed"})
                self.assertEqual({s["stage"] for s in stats["by_stage"]}, {"edit", "triage"})

                # Project filter
                st_pa, pa = self._req(f"{base}/api/v1/stats?period=7d&project_id=proj-a", token="t-read")
                self.assertEqual(st_pa, 200)
                self.assertEqual(pa["totals"]["tasks_count"], 1)
                self.assertAlmostEqual(pa["totals"]["duration_seconds"], 150.0, places=1)
                self.assertEqual(pa["by_project"][0]["daily_limit_usd"], 40.0)

                # Invalid period rejected
                st_bad, _ = self._req(f"{base}/api/v1/stats?period=999d", token="t-read")
                self.assertEqual(st_bad, 400)

                # Task feed and detail include duration_seconds
                st_tl, tl = self._req(f"{base}/api/v1/tasks?include_archived=true", token="t-read")
                self.assertEqual(st_tl, 200)
                by_key = {t["task_key"]: t for t in tl["tasks"]}
                self.assertAlmostEqual(by_key["A-1"]["total_duration_seconds"], 150.0, places=1)
                st_td, td = self._req(f"{base}/api/v1/tasks/proj-a/A-1", token="t-read")
                self.assertEqual(st_td, 200)
                self.assertAlmostEqual(td["task"]["total_duration_seconds"], 150.0, places=1)
                self.assertAlmostEqual(td["attempts"][0]["duration_seconds"], 150.0, places=1)
            finally:
                server.stop()
                store.close()

    def test_approving_or_unblocking_open_pr_overlap_clears_dependency_approval_and_requeues(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "app"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            tcfg = TrackerConfig(board_id="b-ov", type="memory", todo="TO DO", progress="IN PROGRESS")
            prof = ProjectProfile(
                id="proj-ov",
                repos={"app": RepoConfig(alias="app", path=repo)},
                tracker=tcfg,
            )
            tracker = InMemoryTracker(tcfg)
            t1 = tracker.create_task(title="Approve overlap task", description="D1")
            t2 = tracker.create_task(title="Unblock overlap task", description="D2")
            tracker.transition(t1, "IN PROGRESS", idempotency_key="mv-t1")
            tracker.transition(t2, "IN PROGRESS", idempotency_key="mv-t2")

            for idx, (tk, rid, apid) in enumerate([(t1.key, "r-ov-1", "ap-ov-1"), (t2.key, "r-ov-2", "ap-ov-2")], 1):
                store.upsert_run(
                    run_id=rid,
                    project_id="proj-ov",
                    board_id="b-ov",
                    task_key=tk,
                    task_version=1,
                    work_type="bug",
                    complexity="low",
                    status="awaiting_approval",
                    summary="Overlaps open PR",
                )
                store.sync_task_board_state("proj-ov", tk, board_status="IN PROGRESS")
                store.create_approval(
                    apid,
                    rid,
                    "proj-ov",
                    "open_pr_overlap",
                    {"task_key": tk, "pr_number": 941},
                )
                store.add_dependency(
                    project_id="proj-ov",
                    board_id="b-ov",
                    blocked_key=tk,
                    blocker_key=f"pr:app:{940 + idx}|https://git.example.com/org/app/pulls/{940 + idx}",
                    reason="covered_by_open_pr",
                )

            def _resume(pid: str, tk: str, kind: str) -> dict:
                t_obj = tracker.get_task(tk)
                tracker.transition(t_obj, "TO DO", idempotency_key=f"res-{tk}-{kind}")
                return {"resumed": True, "task_key": tk, "moved_to": "TO DO"}

            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof],
                approval_resume_handler=_resume,
                tracker_lookup=lambda pid: tracker if pid == "proj-ov" else None,
            )
            auth = AuthContext(actor="op", scope="control")

            # 1) Approving open_pr_overlap clears dependency, moves card to TO DO, and leaves effective_status=queued
            service.decide_approval(auth, "ap-ov-1", decision="approved")
            self.assertEqual(tracker.get_task(t1.key).status, "TO DO")
            self.assertEqual(
                [d for d in store.list_dependencies(status="waiting", project_id="proj-ov") if d["blocked_key"] == t1.key],
                [],
            )
            d1 = service.get_task_detail(auth, "proj-ov", t1.key)
            self.assertEqual(d1["task"]["effective_status"], "queued")
            self.assertEqual(d1["task"]["board_status"], "TO DO")
            self.assertIsNone(d1["pending_approval"])

            # 2) Unblocking clears waiting dependency, resolves stale pending approval, and requeues internally without mutating external board
            ures = service.unblock_task(auth, "proj-ov", t2.key)
            self.assertEqual(ures["resolved_approvals"], ["ap-ov-2"])
            self.assertEqual(store.get_internal_task("b-ov", t2.key)["stage"], "ready")
            self.assertEqual(store.get_approval("ap-ov-2")["status"], "approved")
            d2 = service.get_task_detail(auth, "proj-ov", t2.key)
            self.assertEqual(d2["task"]["effective_status"], "ready")
            self.assertIsNone(d2["pending_approval"])
            store.close()

    def test_task_feed_and_detail_expose_work_type_label_and_status_reason(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof = ProjectProfile(
                id="p-meta",
                repos={"app": RepoConfig(alias="app", path=root / "missing")},
                tracker=TrackerConfig(board_id="b-meta", type="memory"),
            )
            store.upsert_run(
                run_id="r-ad",
                project_id="p-meta",
                board_id="b-meta",
                task_key="PM-1",
                task_version=1,
                work_type="bug",
                status="already_done",
                summary="Флаг уже есть в коде.",
            )
            store.set_internal_task_stage(
                "b-meta",
                "PM-1",
                "done",
                project_id="p-meta",
                work_type="bug",
                title="Старая задача",
            )
            store.upsert_run(
                run_id="r-def",
                project_id="p-meta",
                board_id="b-meta",
                task_key="PM-2",
                task_version=1,
                work_type="feature",
                status="deferred",
                summary="Нужна новая кнопка.",
            )
            store.set_internal_task_stage(
                "b-meta",
                "PM-2",
                "deferred",
                project_id="p-meta",
                work_type="feature",
                title="Новая кнопка",
            )
            store.set_internal_task_stage(
                "b-meta",
                "PM-3",
                "needs_attention",
                project_id="p-meta",
                work_type="chore",
                title="Сломанная задача",
            )

            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof])
            auth = AuthContext(actor="op", scope="read")
            feed = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}

            self.assertEqual(feed["PM-1"]["work_type_label"], "Баг")
            self.assertEqual(feed["PM-1"]["status_reason"], "Уже реализовано в коде")
            self.assertEqual(feed["PM-2"]["work_type_label"], "Фича")
            self.assertEqual(feed["PM-2"]["status_reason"], "Отложено: фича")
            self.assertEqual(feed["PM-3"]["work_type_label"], "Задача")
            self.assertEqual(feed["PM-3"]["status_reason"], "Требует разбора")

            det1 = service.get_task_detail(auth, "p-meta", "PM-1")["task"]
            self.assertEqual(det1["work_type_label"], "Баг")
            self.assertEqual(det1["status_reason"], "Уже реализовано в коде")
            det3 = service.get_task_detail(auth, "p-meta", "PM-3")["task"]
            self.assertEqual(det3["work_type_label"], "Задача")
            self.assertEqual(det3["status_reason"], "Требует разбора")

            # Requeueing a pr_conflict/failed task in internal_tasks reflects immediately in both feed and detail
            store.upsert_run(
                run_id="r-conf",
                project_id="p-meta",
                board_id="b-meta",
                task_key="PM-4",
                task_version=1,
                work_type="feature",
                status="pr_conflict",
                summary="Conflict",
            )
            store.set_internal_task_stage("b-meta", "PM-4", "ready", project_id="p-meta", work_type="feature", title="Конфликт")
            feed2 = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}
            self.assertEqual(feed2["PM-4"]["simple_status"], "ready")
            self.assertEqual(service.get_task_detail(auth, "p-meta", "PM-4")["task"]["simple_status"], "ready")
            store.set_internal_task_stage("b-meta", "PM-4", "unlabeled", project_id="p-meta", work_type="feature", title="Конфликт")
            feed3 = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}
            self.assertEqual(feed3["PM-4"]["simple_status"], "unlabeled")
            self.assertEqual(service.get_task_detail(auth, "p-meta", "PM-4")["task"]["simple_status"], "unlabeled")

            # Stale external board_status ("В работе" / "Отложено") must NOT override explicit internal ready stage
            store.upsert_run(
                run_id="r-bex",
                project_id="p-meta",
                board_id="b-meta",
                task_key="PM-5",
                task_version=1,
                work_type="bug",
                status="budget_exhausted",
                summary="Daily USD budget exhausted",
            )
            store.sync_task_board_state("p-meta", "PM-5", board_status="В работе")
            store.set_internal_task_stage("b-meta", "PM-5", "ready", project_id="p-meta", work_type="bug", title="Бюджет")

            store.upsert_run(
                run_id="r-def",
                project_id="p-meta",
                board_id="b-meta",
                task_key="PM-6",
                task_version=1,
                work_type="bug",
                status="deferred",
                summary="Отложено",
            )
            store.sync_task_board_state("p-meta", "PM-6", board_status="Отложено")
            store.set_internal_task_stage("b-meta", "PM-6", "ready", project_id="p-meta", work_type="bug", title="Возврат из отложено")

            feed4 = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}
            for key in ("PM-5", "PM-6"):
                self.assertEqual(feed4[key]["effective_status"], "ready")
                self.assertEqual(feed4[key]["simple_status"], "ready")
                self.assertEqual(feed4[key]["status_group"], "queued")
                det_k = service.get_task_detail(auth, "p-meta", key)["task"]
                self.assertEqual(det_k["effective_status"], "ready")
                self.assertEqual(det_k["simple_status"], "ready")
                self.assertEqual(det_k["status_group"], "queued")

            # Project autonomy exposes circuit breaker & post_merge_stats, and resume endpoint resets it
            store.set_flag("auto_merge_paused:p-meta", "PM-9: fatal error")
            journal.emit(str(uuid4()), "post_merge_check", "confirmed", {"ok": True}, project_id="p-meta")
            journal.emit(str(uuid4()), "post_merge_check", "rejected", {"ok": False}, project_id="p-meta")
            pdet = service.get_project_detail(auth, "p-meta")
            self.assertTrue(pdet["autonomy"]["auto_merge_paused"])
            self.assertIn("PM-9", pdet["autonomy"]["auto_merge_pause_reason"])
            self.assertEqual(pdet["autonomy"]["post_merge_stats"], {"passed": 1, "failed": 1, "total": 2})

            ctrl_auth = AuthContext(actor="op", scope="control")
            resumed = service.resume_project_auto_merge(ctrl_auth, "p-meta")
            self.assertTrue(resumed["ok"])
            self.assertTrue(resumed["was_paused"])
            self.assertFalse(resumed["project"]["autonomy"]["auto_merge_paused"])
            store.close()

    def test_delivery_status_surfaces_staging_merge_and_post_merge_windows(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import AutonomyPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof = ProjectProfile(
                id="p-deliv",
                tracker=TrackerConfig(board_id="b-deliv", type="memory"),
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
                autonomy=AutonomyPolicy(
                    auto_merge="safe",
                    stage_verify_cmd="echo ok",
                    post_merge_check_cmd="echo ok",
                    post_merge_check_delays_min=(5, 30),
                ),
            )
            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof])
            auth = AuthContext(actor="op", scope="read")

            # 1) On merge: auto_merge rejected (manual), then stage_verify passed later -> still keeps manual gate reason
            store.upsert_run(
                run_id="r-m1", project_id="p-deliv", board_id="b-deliv", task_key="DLV-1",
                task_version=1, work_type="bug", status="published",
                pr_urls={"r": "https://example/pr/1"}, summary="Fix tariff check",
            )
            journal.emit(
                str(uuid4()), "auto_merge", "info",
                {"eligible": False, "reason": "touches require_human_merge_paths"},
                project_id="p-deliv", run_id="r-m1", task_key="DLV-1",
            )
            journal.emit(
                str(uuid4()), "stage_verify", "confirmed",
                {"ok": True, "summary": "php7.4 ok; phpunit ok"},
                project_id="p-deliv", run_id="r-m1", task_key="DLV-1",
            )

            # 2) Auto-merged: +5m passed, +30m still pending -> partial 1/2
            store.upsert_run(
                run_id="r-m2", project_id="p-deliv", board_id="b-deliv", task_key="DLV-2",
                task_version=1, work_type="bug", status="merged",
                pr_urls={"r": "https://example/pr/2"}, summary="[Автосмерджено] Fix bug",
            )
            journal.emit(
                str(uuid4()), "stage_verify", "confirmed",
                {"ok": True, "summary": "php7.4 ok"},
                project_id="p-deliv", run_id="r-m2", task_key="DLV-2",
            )
            journal.emit(
                str(uuid4()), "pr_merged", "confirmed",
                {"actor": "autofixer:auto_merge", "auto_merge": "safe"},
                project_id="p-deliv", run_id="r-m2", task_key="DLV-2",
            )
            journal.emit(
                str(uuid4()), "post_merge_check", "confirmed",
                {"ok": True, "window_min": 5, "summary": "Prod OK"},
                project_id="p-deliv", run_id="r-m2", task_key="DLV-2",
            )

            # 3) Merged then failed prod check with nested revert info (as emitted by SupervisorEngine)
            store.upsert_run(
                run_id="r-m3", project_id="p-deliv", board_id="b-deliv", task_key="DLV-3",
                task_version=1, work_type="bug", status="merged",
                pr_urls={"r": "https://example/pr/3"}, summary="[Автосмерджено] Risky bug",
            )
            journal.emit(
                str(uuid4()), "post_merge_check", "rejected",
                {
                    "ok": False,
                    "window_min": 5,
                    "summary": "PHP Fatal error",
                    "revert": {"ok": True, "pr_urls": {"r": "https://example/pr/99"}},
                },
                project_id="p-deliv", run_id="r-m3", task_key="DLV-3",
            )

            feed = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}

            ds1 = feed["DLV-1"]["delivery_status"]
            self.assertEqual(ds1["stage_verify"]["status"], "passed")
            self.assertEqual(ds1["merge"]["status"], "manual")
            self.assertEqual(ds1["badge"], "Ручной мердж")
            self.assertEqual(feed["DLV-1"]["status_reason"], "Ручной мердж: чувствительные пути")

            ds2 = feed["DLV-2"]["delivery_status"]
            self.assertEqual(ds2["merge"]["status"], "auto_merged")
            self.assertEqual(ds2["post_merge"]["status"], "partial")
            self.assertEqual(ds2["post_merge"]["passed"], 1)
            self.assertEqual(ds2["post_merge"]["expected"], 2)
            self.assertEqual(ds2["badge"], "Прод ✓ 1/2")

            ds3 = feed["DLV-3"]["delivery_status"]
            self.assertEqual(ds3["post_merge"]["status"], "failed")
            self.assertEqual(ds3["revert_pr_urls"], {"r": "https://example/pr/99"})
            self.assertEqual(ds3["badge"], "Прод ✗ · откат")

            # Detail endpoint returns the same delivery_status contract
            det2 = service.get_task_detail(auth, "p-deliv", "DLV-2")["task"]
            self.assertEqual(det2["delivery_status"]["badge"], "Прод ✓ 1/2")
            self.assertEqual(len(det2["delivery_status"]["post_merge"]["checks"]), 1)

            # After +30m check also passes, DLV-2 moves to passed 2/2
            journal.emit(
                str(uuid4()), "post_merge_check", "confirmed",
                {"ok": True, "window_min": 30, "summary": "Prod OK 30m"},
                project_id="p-deliv", run_id="r-m2", task_key="DLV-2",
            )
            det2_after = service.get_task_detail(auth, "p-deliv", "DLV-2")["task"]
            self.assertEqual(det2_after["delivery_status"]["post_merge"]["status"], "passed")
            self.assertEqual(det2_after["delivery_status"]["badge"], "Прод ✓ 2/2")
            store.close()

    def test_outage_resilience_states_in_control_api_and_delivery_status(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import AutonomyPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof = ProjectProfile(
                id="p-out",
                tracker=TrackerConfig(board_id="b-out", type="memory"),
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
                autonomy=AutonomyPolicy(
                    auto_merge="safe",
                    stage_verify_cmd="echo ok",
                    post_merge_check_cmd="echo ok",
                    post_merge_check_delays_min=(5, 30),
                ),
            )
            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof])
            auth = AuthContext(actor="op", scope="read")

            # 1) deferred_infra run -> ready/queued, not problem, clear status_reason + Стенд ⏳ if stage_verify deferred
            store.upsert_run(
                run_id="r-inf", project_id="p-out", board_id="b-out", task_key="OUT-1",
                task_version=1, work_type="bug", status="deferred_infra",
                summary="Временная ошибка сервиса (stage_verify): SSH timeout",
            )
            journal.emit(
                str(uuid4()), "stage_verify", "deferred",
                {"ok": False, "infra_error": True, "summary": "SSH timeout"},
                project_id="p-out", run_id="r-inf", task_key="OUT-1",
            )

            # 2) post_merge_check deferred -> excluded from failed count, shown as deferred / Прод ⏳ (сервис)
            store.upsert_run(
                run_id="r-pmdef", project_id="p-out", board_id="b-out", task_key="OUT-2",
                task_version=1, work_type="bug", status="merged",
                pr_urls={"r": "https://example/pr/2"}, summary="[Автосмерджено] Fix",
            )
            journal.emit(
                str(uuid4()), "post_merge_check", "deferred",
                {"ok": False, "infra_error": True, "window_min": 5, "summary": "prod SSH timeout"},
                project_id="p-out", run_id="r-pmdef", task_key="OUT-2",
            )

            # 3) Transient auto_merge rejection after stage_verify confirmed -> merge.status == "retrying"
            store.upsert_run(
                run_id="r-amret", project_id="p-out", board_id="b-out", task_key="OUT-3",
                task_version=1, work_type="bug", status="published",
                pr_urls={"r": "https://example/pr/4487"}, summary="Fix retry",
            )
            journal.emit(
                str(uuid4()), "stage_verify", "confirmed",
                {"ok": True, "summary": "php7.4 ok"},
                project_id="p-out", run_id="r-amret", task_key="OUT-3",
            )
            journal.emit(
                str(uuid4()), "auto_merge", "rejected",
                {"blockers": ["web: merge failed (<urlopen error timed out>)"]},
                project_id="p-out", run_id="r-amret", task_key="OUT-3",
            )

            feed = {t["task_key"]: t for t in service.list_tasks(auth, limit=20)["tasks"]}

            t1 = feed["OUT-1"]
            self.assertEqual(t1["effective_status"], "ready")
            self.assertEqual(t1["simple_status"], "ready")
            self.assertEqual(t1["status_group"], "queued")
            self.assertEqual(t1["status_reason"], "Ожидает сервис / VPN")
            self.assertEqual(t1["delivery_status"]["stage_verify"]["status"], "deferred")
            self.assertEqual(t1["delivery_status"]["badge"], "Стенд ⏳")
            self.assertEqual(t1["delivery_status"]["badge_tone"], "attention")

            self.assertEqual(store.count_post_merge_checks(project_id="p-out"), {"passed": 0, "failed": 0, "total": 0})
            t2 = feed["OUT-2"]
            self.assertEqual(t2["delivery_status"]["post_merge"]["status"], "deferred")
            self.assertEqual(t2["delivery_status"]["post_merge"]["failed"], 0)
            self.assertEqual(t2["delivery_status"]["badge"], "Прод ⏳ (сервис)")
            self.assertEqual(t2["delivery_status"]["badge_tone"], "attention")

            t3 = feed["OUT-3"]
            self.assertEqual(t3["delivery_status"]["merge"]["status"], "retrying")
            self.assertEqual(t3["delivery_status"]["badge"], "Ждёт автомерджа")
            self.assertEqual(t3["delivery_status"]["badge_tone"], "attention")
            store.close()

    def test_rejecting_task_approval_closes_as_obsolete_and_drift_reason(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof = ProjectProfile(
                id="p-app",
                tracker=TrackerConfig(board_id="b-app", type="memory"),
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
            )
            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof])
            ctrl = AuthContext(actor="op", scope="control")
            read = AuthContext(actor="op", scope="read")

            # 1) Manual rejection of a task approval closes task cleanly as obsolete/done (not stuck in needs_attention)
            store.upsert_run(
                run_id="r-ap1", project_id="p-app", board_id="b-app", task_key="AP-1",
                task_version=1, work_type="feature", status="awaiting_approval", summary="Plan",
            )
            store.set_internal_task_stage("b-app", "AP-1", "ready_to_merge", project_id="p-app")
            store.create_approval(
                approval_id="ap-1", project_id="p-app", run_id="r-ap1",
                kind="feature_plan", payload={"task_key": "AP-1"},
            )
            service.decide_approval(ctrl, "ap-1", decision="rejected")
            run_after = store.get_run("r-ap1")
            assert run_after is not None
            self.assertEqual(run_after["status"], "obsolete")
            it_after = store.get_internal_task("b-app", "AP-1")
            assert it_after is not None
            self.assertEqual(it_after["stage"], "done")

            # 2) deferred_infra caused by base branch drift shows clear reason in feed
            store.upsert_run(
                run_id="r-drf", project_id="p-app", board_id="b-app", task_key="DRF-2",
                task_version=1, work_type="bug", status="deferred_infra",
                summary="Базовая ветка обновилась во время публикации (repo web: base branch drifted); возвращено в очередь.",
            )
            feed = {t["task_key"]: t for t in service.list_tasks(read, limit=20)["tasks"]}
            self.assertEqual(feed["AP-1"]["simple_status"], "done")
            self.assertEqual(feed["DRF-2"]["simple_status"], "ready")
            self.assertEqual(feed["DRF-2"]["status_reason"], "Обновилась базовая ветка")
            store.close()

    def test_shared_board_unbound_tasks_prefer_standard_project_and_deferred_work_type_reasons(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            tcfg = TrackerConfig(board_id="b-shared", type="memory")
            prof_self = ProjectProfile(
                id="autofixer-self",
                mode="self_repair",
                tracker=tcfg,
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
            )
            prof_prod = ProjectProfile(
                id="th-parser",
                mode="standard",
                tracker=tcfg,
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
            )
            # Intentionally pass self_repair first (alphabetical order)
            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof_self, prof_prod])
            read = AuthContext(actor="op", scope="read")

            store.sync_external_task("b-shared", "SH-1", title="Research spike", task_type="Task")
            store.set_internal_task_stage("b-shared", "SH-1", "deferred", work_type="research")
            store.sync_external_task("b-shared", "SH-2", title="Manual QA", task_type="Task")
            store.set_internal_task_stage("b-shared", "SH-2", "deferred", work_type="manual")

            feed = {t["task_key"]: t for t in service.list_tasks(read, limit=20)["tasks"]}
            self.assertEqual(feed["SH-1"]["project_id"], "th-parser")
            self.assertEqual(feed["SH-1"]["work_type_label"], "Исследование")
            self.assertEqual(feed["SH-1"]["status_reason"], "Отложено: исследование")
            self.assertEqual(feed["SH-2"]["project_id"], "th-parser")
            self.assertEqual(feed["SH-2"]["work_type_label"], "Ручная")
            self.assertEqual(feed["SH-2"]["status_reason"], "Отложено: ручная задача")
            store.close()

    def test_needs_attention_not_overridden_by_todo_paused_label_and_quarantine_visibility(self):
        from autofixer.control.service import AuthContext
        from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.core.receipts import ReceiptStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            tcfg = TrackerConfig(board_id="b-vis", type="memory", todo="TO DO")
            prof = ProjectProfile(
                id="p-vis",
                tracker=tcfg,
                repos={"r": RepoConfig(alias="r", path=repo, base="main")},
            )
            rstore = ReceiptStore(root / "receipts" / "p-vis.json")
            rstore.quarantine("VIS-Q", {"key": "VIS-Q"}, "partial_publish_recovery_failed")
            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[prof],
                receipt_stores={"p-vis": rstore},
            )
            read = AuthContext(actor="op", scope="read")

            # 1) failed run with internal_tasks.stage=needs_attention + board_status="TO DO" must stay needs_attention (no queue_pos!)
            store.upsert_run(
                run_id="r-na", project_id="p-vis", board_id="b-vis", task_key="VIS-NA",
                task_version=1, work_type="bug", status="failed", summary="Failed after 4 attempts",
            )
            store.sync_task_board_state("p-vis", "VIS-NA", board_status="TO DO")
            store.set_internal_task_stage("b-vis", "VIS-NA", "needs_attention", project_id="p-vis", board_status="TO DO")

            # 2) paused run summary must say "На паузе", NOT "Не размечено"
            store.upsert_run(
                run_id="r-p", project_id="p-vis", board_id="b-vis", task_key="VIS-P",
                task_version=1, work_type="bug", status="paused", summary="Сессия на паузе (ожидает оператора)",
            )
            store.set_internal_task_stage("b-vis", "VIS-P", "in_progress", project_id="p-vis")

            # 3) ready task quarantined in ReceiptStore must surface as needs_attention with clear reason
            store.upsert_run(
                run_id="r-q", project_id="p-vis", board_id="b-vis", task_key="VIS-Q",
                task_version=1, work_type="bug", status="failed", summary="Recovered by supervisor",
            )
            store.set_internal_task_stage("b-vis", "VIS-Q", "ready", project_id="p-vis")

            feed = {t["task_key"]: t for t in service.list_tasks(read, limit=20)["tasks"]}
            self.assertEqual(feed["VIS-NA"]["simple_status"], "needs_attention")
            self.assertIsNone(feed["VIS-NA"].get("queue_position"))
            self.assertNotIn("Не размечено", feed["VIS-P"]["human_summary"])
            self.assertIn("На паузе", feed["VIS-P"]["human_summary"])
            self.assertEqual(feed["VIS-Q"]["simple_status"], "needs_attention")
            self.assertEqual(feed["VIS-Q"]["status_reason"], "Карантин публикации (нужен сброс)")
            store.close()

    def test_ui_verify_delivery_status_artifact_endpoint_and_telegram_send_photo(self):
        import urllib.error
        import urllib.request
        from autofixer.control.http import ControlHttpServer
        from autofixer.control.service import AuthContext
        from autofixer.core.models import AutonomyPolicy, ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.messengers.base import MessengerGateway
        from autofixer.messengers.telegram import TelegramBotAdapter

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "web"
            repo.mkdir()
            store = StateStore(root / "state.db")
            journal = EventJournal(store, component="control")
            budgets = BudgetManager(store)
            prof = ProjectProfile(
                id="p-ui",
                tracker=TrackerConfig(board_id="b-ui", type="memory"),
                repos={"web": RepoConfig(alias="web", path=repo, base="main")},
                autonomy=AutonomyPolicy(
                    auto_merge="safe",
                    post_merge_check_cmd="true",
                    post_merge_check_delays_min=(5,),
                    ui_path_patterns=("views/**",),
                    ui_stage_verify_cmd="true",
                    ui_post_merge_cmd="true",
                ),
            )
            service = ControlService(store=store, journal=journal, budgets=budgets, profiles=[prof])
            read_auth = AuthContext(actor="op", scope="read")

            # (a) delivery_status.ui_verify across all states + count_post_merge_checks untouched
            cases = [
                ("r-pass", "UI-1", "ui_post_merge", "confirmed", {"ok": True, "summary": "UI ok", "screenshots": ["ok.png"]}, "passed", "prod", "UI ✓"),
                ("r-fail", "UI-2", "ui_post_merge", "rejected", {"ok": False, "summary": "JS error", "screenshots": ["err.png"]}, "failed", "prod", "UI ✗"),
                ("r-auth", "UI-3", "ui_post_merge", "deferred", {"ok": False, "auth_expired": True, "summary": "cookie expired"}, "auth_expired", "prod", "UI 🔑"),
                ("r-def", "UI-4", "ui_post_merge", "deferred", {"ok": False, "infra_error": True, "summary": "timeout"}, "deferred", "prod", "UI ⏳"),
                ("r-skip", "UI-5", "ui_stage_verify", "info", {"ok": True, "skipped": True, "summary": "staging diverged"}, "skipped", "staging", ""),
            ]
            for rid, tk, stg, ev_st, det, _exp_status, _exp_phase, _exp_badge_sub in cases:
                store.upsert_run(
                    run_id=rid, project_id="p-ui", board_id="b-ui", task_key=tk,
                    task_version=1, work_type="bug", status="merged",
                    branch=f"repair/{tk.lower()}-v1", pr_urls={"web": f"https://example.org/pr/{tk}"},
                )
                journal.emit(
                    str(uuid4()), "post_merge_check", "confirmed",
                    {"window_min": 5, "ok": True, "summary": "0 errors"},
                    project_id="p-ui", run_id=rid, task_key=tk, task_version=1,
                )
                journal.emit(
                    str(uuid4()), stg, ev_st, det,
                    project_id="p-ui", run_id=rid, task_key=tk, task_version=1,
                )

            self.assertEqual(store.count_post_merge_checks(project_id="p-ui"), {"passed": 5, "failed": 0, "total": 5})
            feed = {t["task_key"]: t for t in service.list_tasks(read_auth, limit=20)["tasks"]}
            for _rid, tk, _stg, _ev_st, _det, exp_status, exp_phase, exp_badge_sub in cases:
                ds = feed[tk]["delivery_status"]
                self.assertIn("ui_verify", ds)
                self.assertEqual(ds["ui_verify"]["status"], exp_status)
                self.assertEqual(ds["ui_verify"]["phase"], exp_phase)
                if exp_badge_sub:
                    self.assertIn(exp_badge_sub, ds["badge"])
                det_ds = service.get_task_detail(read_auth, "p-ui", tk)["task"]["delivery_status"]
                self.assertEqual(det_ds["ui_verify"]["status"], exp_status)

            # (b) GET /api/v1/runs/{run_id}/ui-artifacts/{filename} containment & auth
            art_dir = root / "ui-artifacts" / "r-fail"
            art_dir.mkdir(parents=True)
            png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
            (art_dir / "err.png").write_bytes(png_bytes)
            (art_dir / "notes.txt").write_text("not an image", encoding="utf-8")
            outside = root / "secret.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\nsecret")
            (art_dir / "link.png").symlink_to(outside)

            srv = ControlHttpServer(
                service,
                host="127.0.0.1",
                port=0,
                tokens={"read-tok": "read", "ctrl-tok": "control"},
            )
            _, port = srv.start_background()
            try:
                base = f"http://127.0.0.1:{port}"
                # Valid read-scoped image request
                req_ok = urllib.request.Request(
                    f"{base}/api/v1/runs/r-fail/ui-artifacts/err.png",
                    headers={"Authorization": "Bearer read-tok"},
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                    self.assertEqual(resp.read(), png_bytes)

                # Unauthenticated -> 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_unauth:
                    urllib.request.urlopen(f"{base}/api/v1/runs/r-fail/ui-artifacts/err.png", timeout=5)
                self.assertEqual(ctx_unauth.exception.code, 401)

                # Non-image, symlink, traversal, missing -> 400/404
                for bad_name in ("notes.txt", "link.png", "..%2F..%2Fsecret.png", "missing.png"):
                    req_bad = urllib.request.Request(
                        f"{base}/api/v1/runs/r-fail/ui-artifacts/{bad_name}",
                        headers={"Authorization": "Bearer read-tok"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                        urllib.request.urlopen(req_bad, timeout=5)
                    self.assertIn(ctx_bad.exception.code, (400, 404))
            finally:
                srv.stop()

            # (c) TelegramBotAdapter.send_photo multipart build + fallback to send_message
            gw = MessengerGateway(service, allowed_user_ids={"123"})
            sent_multipart: list[tuple[str, bytes, str]] = []
            sent_json: list[tuple[str, dict]] = []

            def _fake_http(method: str, payload: dict):
                sent_json.append((method, payload))
                return {"ok": True, "result": {"message_id": 1}}

            tg = TelegramBotAdapter(gw, http_call=_fake_http)
            photo_path = art_dir / "err.png"
            # Mock raw multipart sender to verify exact payload structure
            orig_send_mp = getattr(tg, "_call_api_multipart", None)
            self.assertIsNotNone(orig_send_mp)

            def _cap_mp(method: str, body: bytes, content_type: str, *, timeout: int = 35):
                sent_multipart.append((method, body, content_type))
                return {"ok": True, "result": {"message_id": 2}}

            tg._call_api_multipart = _cap_mp  # type: ignore[method-assign]
            res_ok = tg.send_photo("123", photo_path, "UI failed on /tools")
            self.assertTrue(res_ok.get("ok"))
            self.assertEqual(len(sent_multipart), 1)
            self.assertEqual(sent_multipart[0][0], "sendPhoto")
            self.assertIn("multipart/form-data; boundary=", sent_multipart[0][2])
            self.assertIn(b'name="chat_id"', sent_multipart[0][1])
            self.assertIn(b'name="caption"', sent_multipart[0][1])
            self.assertIn(b'filename="err.png"', sent_multipart[0][1])
            self.assertIn(png_bytes, sent_multipart[0][1])

            # Fallback to send_message when multipart upload fails
            def _fail_mp(method: str, body: bytes, content_type: str, *, timeout: int = 35):
                raise OSError("network reset")

            tg._call_api_multipart = _fail_mp  # type: ignore[method-assign]
            res_fb = tg.send_photo("123", photo_path, "Fallback caption")
            self.assertTrue(res_fb.get("ok"))
            self.assertEqual(len(sent_json), 1)
            self.assertEqual(sent_json[0][0], "sendMessage")
            self.assertEqual(sent_json[0][1]["text"], "Fallback caption")

            # (d) Merged eligible UI run with no UI events yet reports ui_verify.status == "pending" & stale screenshots reset on newer event
            store.upsert_run(
                run_id="r-pend", project_id="p-ui", board_id="b-ui", task_key="UI-PEND",
                task_version=1, work_type="bug", status="merged",
                branch="repair/ui-pend", pr_urls={"web": "https://example.org/pr/pend"},
                diff_text="--- a/views/btn.html\n+++ b/views/btn.html\n@@ -1 +1 @@\n-a\n+b\n",
            )
            feed_p = {t["task_key"]: t for t in service.list_tasks(read_auth, limit=30)["tasks"]}
            self.assertEqual(feed_p["UI-PEND"]["delivery_status"]["ui_verify"]["status"], "pending")
            self.assertIn("UI ⏳", feed_p["UI-PEND"]["delivery_status"]["badge"])
            det_p = service.get_task_detail(read_auth, "p-ui", "UI-PEND")["task"]["delivery_status"]
            self.assertEqual(det_p["ui_verify"]["status"], "pending")

            # Newer deferred event clears stale screenshots from earlier staging event
            journal.emit(
                str(uuid4()), "ui_stage_verify", "confirmed",
                {"ok": True, "summary": "stg ok", "screenshots": ["old_stg.png"]},
                project_id="p-ui", run_id="r-pend", task_key="UI-PEND", task_version=1,
            )
            journal.emit(
                str(uuid4()), "ui_post_merge", "deferred",
                {"ok": False, "auth_expired": True, "summary": "cookie expired"},
                project_id="p-ui", run_id="r-pend", task_key="UI-PEND", task_version=1,
            )
            det_p2 = service.get_task_detail(read_auth, "p-ui", "UI-PEND")["task"]["delivery_status"]
            self.assertEqual(det_p2["ui_verify"]["status"], "auth_expired")
            self.assertEqual(det_p2["ui_verify"]["screenshots"], [])

            # (e) Failed/needs_attention run with no PR must NOT show green "Стенд ✓" badge or merge.status == "ready"
            store.upsert_run(
                run_id="r-fail-stg", project_id="p-ui", board_id="b-ui", task_key="UI-FAIL-STG",
                task_version=1, work_type="bug", status="failed", summary="Publish crashed",
            )
            store.set_internal_task_stage("b-ui", "UI-FAIL-STG", "needs_attention", project_id="p-ui")
            journal.emit(
                str(uuid4()), "stage_verify", "confirmed",
                {"ok": True, "summary": "Staging ok"},
                project_id="p-ui", run_id="r-fail-stg", task_key="UI-FAIL-STG", task_version=1,
            )
            det_fs = service.get_task_detail(read_auth, "p-ui", "UI-FAIL-STG")["task"]["delivery_status"]
            self.assertEqual(det_fs["merge"]["status"], "none")
            self.assertEqual(det_fs["badge"], "")
            store.close()

    def test_unhold_moves_deferred_task_to_ready_and_clears_skip_flags(self):
        from autofixer.core.models import BudgetPolicy, ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            prof = ProjectProfile(
                id="proj-d",
                mode="standard",
                tracker=TrackerConfig(board_id="b-d", type="vibe", project="PRJ", todo="TO DO", progress="IN PROGRESS"),
                repos={"app": RepoConfig(alias="app", path=repo_dir)},
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )
            # D-1: unrun deferred feature with classifier_skip + infra_backoff flags (not held)
            store.set_internal_task_stage(
                "b-d", "D-1", "deferred", project_id="proj-d", title="Deferred feature", work_type="feature"
            )
            store.set_flag("classifier_skip:b-d:D-1", "1:deferred_feature")
            store.set_flag("infra_backoff:proj-d:D-1", "9999999999:quota")
            # D-2: already done task (must not be reverted to ready)
            store.set_internal_task_stage(
                "b-d", "D-2", "done", project_id="proj-d", title="Completed task", work_type="bug"
            )
            # D-3: deferred task with a prior deferred run
            store.set_internal_task_stage(
                "b-d", "D-3", "deferred", project_id="proj-d", title="Deferred manual", work_type="manual"
            )
            store.upsert_run(
                run_id="r-d3", project_id="proj-d", board_id="b-d", task_key="D-3",
                task_version=1, work_type="manual", complexity="low", status="deferred",
                summary="Deferred by triage", task_title="Deferred manual",
            )

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[prof],
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # Before unhold: D-1 is deferred with queue_position=None in both list and detail
                st_l, res_l = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st_l, 200)
                by_k = {t["task_key"]: t for t in res_l["tasks"]}
                self.assertEqual(by_k["D-1"]["simple_status"], "deferred")
                self.assertIsNone(by_k["D-1"]["queue_position"])
                self.assertFalse(by_k["D-1"]["held"])

                st_d1_pre, det_d1_pre = self._req(f"{base}/api/v1/tasks/proj-d/D-1", token="t-read")
                self.assertEqual(st_d1_pre, 200)
                self.assertEqual(det_d1_pre["task"]["simple_status"], "deferred")
                self.assertIsNone(det_d1_pre["task"]["queue_position"])

                # Unhold D-1 -> moves internal stage to ready, preserves work_type, clears skip/backoff flags
                st_u1, u1 = self._req(
                    f"{base}/api/v1/tasks/proj-d/D-1/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "unhold"},
                    idem="unhold-d1",
                )
                self.assertEqual(st_u1, 200)
                self.assertFalse(u1["control"]["held"])
                self.assertIsNotNone(u1["queue_position"])
                it1 = store.get_internal_task("b-d", "D-1")
                self.assertIsNotNone(it1)
                self.assertEqual(it1["stage"], "ready")
                self.assertEqual(it1["work_type"], "feature")
                self.assertIsNone(store.get_flag("classifier_skip:b-d:D-1"))
                self.assertIsNone(store.get_flag("infra_backoff:proj-d:D-1"))

                st_l2, res_l2 = self._req(f"{base}/api/v1/tasks", token="t-read")
                self.assertEqual(st_l2, 200)
                by_k2 = {t["task_key"]: t for t in res_l2["tasks"]}
                self.assertEqual(by_k2["D-1"]["simple_status"], "ready")
                self.assertEqual(by_k2["D-1"]["queue_position"], 1)

                st_d1_post, det_d1_post = self._req(f"{base}/api/v1/tasks/proj-d/D-1", token="t-read")
                self.assertEqual(st_d1_post, 200)
                self.assertEqual(det_d1_post["task"]["simple_status"], "ready")
                self.assertEqual(det_d1_post["task"]["queue_position"], 1)

                # Unhold D-3 (with prior deferred run) -> also moves stage to ready
                st_u3, u3 = self._req(
                    f"{base}/api/v1/tasks/proj-d/D-3/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "unhold"},
                    idem="unhold-d3",
                )
                self.assertEqual(st_u3, 200)
                self.assertIsNotNone(u3["queue_position"])
                self.assertEqual(store.get_internal_task("b-d", "D-3")["stage"], "ready")
                st_d3, det_d3 = self._req(f"{base}/api/v1/tasks/proj-d/D-3", token="t-read")
                self.assertEqual(st_d3, 200)
                self.assertEqual(det_d3["task"]["simple_status"], "ready")
                self.assertIsNotNone(det_d3["task"]["queue_position"])

                # Unhold D-2 (done) -> must NOT revert completed task back to ready
                st_u2, _ = self._req(
                    f"{base}/api/v1/tasks/proj-d/D-2/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "unhold"},
                    idem="unhold-d2",
                )
                self.assertEqual(st_u2, 200)
                self.assertEqual(store.get_internal_task("b-d", "D-2")["stage"], "done")
            finally:
                server.stop()
                store.close()

    def test_close_queue_action_closes_internally_and_transitions_tracker_to_done(self):
        from autofixer.core.models import BudgetPolicy, ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
        from autofixer.trackers.base import InMemoryTracker, TrackerError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            store = StateStore(root / "state.db")
            tcfg = TrackerConfig(board_id="b-c", type="vibe", project="CL", todo="TO DO", done="DONE")
            prof = ProjectProfile(
                id="proj-c",
                mode="standard",
                tracker=tcfg,
                repos={"app": RepoConfig(alias="app", path=repo_dir)},
                models=ModelPolicy(),
                budgets=BudgetPolicy(),
            )
            board = InMemoryTracker(tcfg)
            board.seed(Task(board_id="b-c", key="CL-1", version=1, title="Deferred feat", description="D", status="TO DO"))
            board.seed(Task(board_id="b-c", key="CL-2", version=1, title="Queued bug", description="D", status="TO DO"))
            board.seed(Task(board_id="b-c", key="CL-3", version=1, title="Held with approval", description="D", status="APPROVAL"))

            store.replace_board_queue_items(
                "b-c",
                [
                    {"task_key": "CL-1", "title": "Deferred feat", "status": "TO DO", "board_position": 0},
                    {"task_key": "CL-2", "title": "Queued bug", "status": "TO DO", "board_position": 1},
                ],
            )
            store.set_internal_task_stage("b-c", "CL-1", "deferred", project_id="proj-c", title="Deferred feat", work_type="feature")
            store.set_flag("classifier_skip:b-c:CL-1", "1:skip")
            store.set_flag("infra_backoff:proj-c:CL-1", "9999999999:err")
            store.set_internal_task_stage("b-c", "CL-2", "ready", project_id="proj-c", title="Queued bug", work_type="bug")

            store.upsert_task_queue_control(board_id="b-c", task_key="CL-3", project_id="proj-c", held=True, reason="hold")
            store.set_internal_task_stage("b-c", "CL-3", "needs_attention", project_id="proj-c", title="Held with approval", work_type="bug")
            store.upsert_run(
                run_id="r-cl3", project_id="proj-c", board_id="b-c", task_key="CL-3",
                task_version=1, work_type="bug", complexity="low", status="awaiting_approval",
                task_title="Held with approval",
            )
            store.create_approval(
                approval_id="ap-cl3", run_id="r-cl3", project_id="proj-c",
                kind="risk_path", payload={"task_key": "CL-3"},
            )

            fail_next = {"flag": False}
            orig_transition = board.transition

            def _flaky_transition(task_obj, column, *, idempotency_key):
                if fail_next["flag"]:
                    raise TrackerError("temporary tracker outage")
                return orig_transition(task_obj, column, idempotency_key=idempotency_key)

            board.transition = _flaky_transition  # type: ignore[method-assign]

            service = ControlService(
                store=store,
                journal=EventJournal(store, component="control"),
                budgets=BudgetManager(store),
                profiles=[prof],
                tracker_lookup=lambda key: board if key in ("b-c", "proj-c") else None,
            )
            server = ControlHttpServer(service, tokens={"t-read": "read", "t-ctrl": "control"}, host="127.0.0.1", port=0)
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # 1) Close deferred CL-1 -> DONE on board + done internally + flags/queue cleared
                st1, res1 = self._req(
                    f"{base}/api/v1/tasks/proj-c/CL-1/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "close"},
                    idem="close-cl1",
                )
                self.assertEqual(st1, 200)
                self.assertTrue(res1["closed"])
                self.assertTrue(res1["external_closed"])
                self.assertFalse(res1["queued_outbox"])
                self.assertIsNone(res1["queue_position"])
                self.assertEqual(board.get_task("CL-1").status, "DONE")
                self.assertEqual(store.get_internal_task("b-c", "CL-1")["stage"], "done")
                self.assertIsNone(store.get_board_queue_item("b-c", "CL-1"))
                self.assertIsNone(store.get_flag("classifier_skip:b-c:CL-1"))
                self.assertIsNone(store.get_flag("infra_backoff:proj-c:CL-1"))

                st_det1, det1 = self._req(f"{base}/api/v1/tasks/proj-c/CL-1", token="t-read")
                self.assertEqual(st_det1, 200)
                self.assertEqual(det1["task"]["status_group"], "done")
                self.assertEqual(det1["task"]["simple_status"], "done")
                self.assertIsNone(det1["task"]["queue_position"])

                # 2) Close CL-2 during tracker outage -> closes internally + queues outbox transition to DONE
                fail_next["flag"] = True
                st2, res2 = self._req(
                    f"{base}/api/v1/tasks/proj-c/CL-2/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "close"},
                    idem="close-cl2",
                )
                self.assertEqual(st2, 200)
                self.assertTrue(res2["closed"])
                self.assertFalse(res2["external_closed"])
                self.assertTrue(res2["queued_outbox"])
                self.assertEqual(store.get_internal_task("b-c", "CL-2")["stage"], "done")
                ops = store.list_pending_tracker_ops(status="pending")
                self.assertTrue(
                    any(
                        op["task_key"] == "CL-2"
                        and op["op_kind"] == "transition"
                        and op["payload"].get("target_column") == "DONE"
                        for op in ops
                    )
                )

                # 3) Close held CL-3 with pending approval -> clears hold, rejects approval, closes on board
                fail_next["flag"] = False
                st3, res3 = self._req(
                    f"{base}/api/v1/tasks/proj-c/CL-3/queue",
                    method="POST",
                    token="t-ctrl",
                    body={"action": "close"},
                    idem="close-cl3",
                )
                self.assertEqual(st3, 200)
                self.assertTrue(res3["closed"])
                self.assertFalse(res3["control"]["held"])
                self.assertEqual(board.get_task("CL-3").status, "DONE")
                self.assertEqual(store.get_approval("ap-cl3")["status"], "rejected")
                st_det3, det3 = self._req(f"{base}/api/v1/tasks/proj-c/CL-3", token="t-read")
                self.assertEqual(st_det3, 200)
                self.assertEqual(det3["task"]["status_group"], "done")
                self.assertEqual(det3["task"]["simple_status"], "done")
            finally:
                server.stop()
                store.close()


if __name__ == "__main__":
    unittest.main()
