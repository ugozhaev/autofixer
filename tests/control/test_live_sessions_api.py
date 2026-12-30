"""HTTP/Service API tests for interactive live worker sessions."""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from autofixer.control.http import ControlHttpServer
from autofixer.control.service import ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.core.models import BudgetPolicy, ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore


def _http_json(url: str, token: str, method: str = "GET", payload: dict | None = None, idem: str = "") -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    if idem:
        headers["Idempotency-Key"] = idem
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class LiveSessionsControlApiTests(unittest.TestCase):
    def test_full_session_lifecycle_auth_locking_and_secret_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            journal = EventJournal(store)
            budgets = BudgetManager(store)
            profile = ProjectProfile(
                id="proj-x",
                mode="project",
                tracker=TrackerConfig(type="in_memory", board_id="b-1"),
                repos={"app": RepoConfig(alias="app", path=tmp_p, base="main")},
                models=ModelPolicy(worker="agy-worker"),
                budgets=BudgetPolicy(),
            )

            sdir = tmp_p / "sessions" / "run-live-1"
            (sdir / "workspace").mkdir(parents=True)
            (sdir / "gemini").mkdir(parents=True)
            (sdir / "ctl").mkdir(parents=True)

            store.upsert_run(
                run_id="run-live-1",
                project_id="proj-x",
                board_id="b-1",
                task_key="PX-10",
                task_version=1,
                work_type="bug",
                complexity="low",
                status="running",
                task_title="Live session test task",
            )
            store.upsert_live_session(
                run_id="run-live-1",
                project_id="proj-x",
                board_id="b-1",
                task_key="PX-10",
                task_version=1,
                provider="agy",
                tier_name="agy-worker",
                model="gemini-4-neon-high",
                effort="high",
                stage="edit_1",
                conversation_id="conv-live-1",
                status="running",
                interactive_supported=True,
                session_dir=str(sdir),
            )

            turn_gate = threading.Event()
            turn_started = threading.Event()

            def fake_turn_runner(sess, text):
                turn_started.set()
                turn_gate.wait(timeout=3)
                return {"text": f"Ack: {text}", "conversation_id": sess["conversation_id"]}

            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[profile],
                session_turn_runner=fake_turn_runner,
            )
            server = ControlHttpServer(
                service,
                tokens={"read-tok": "read", "ctrl-tok": "control"},
                host="127.0.0.1",
                port=0,
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                # 1. Task detail exposes live_session without leaking session_dir
                code, det = _http_json(f"{base}/api/v1/tasks/proj-x/PX-10", "read-tok")
                self.assertEqual(code, 200)
                ls = det["live_session"]
                self.assertIsNotNone(ls)
                self.assertEqual(ls["run_id"], "run-live-1")
                self.assertEqual(ls["status"], "running")
                self.assertNotIn("session_dir", ls)

                # 2. Read-only token cannot pause
                code, _ = _http_json(f"{base}/api/v1/runs/run-live-1/session/pause", "read-tok", "POST", {}, idem="p-ro")
                self.assertEqual(code, 403)

                # 3. Control token pauses -> writes ctl/pause and sets status=pausing
                code, res = _http_json(f"{base}/api/v1/runs/run-live-1/session/pause", "ctrl-tok", "POST", {}, idem="p-1")
                self.assertEqual(code, 200)
                self.assertEqual(res["session"]["status"], "pausing")
                self.assertTrue((sdir / "ctl" / "pause").is_file())

                # Simulate worker finishing SIGINT interrupt -> paused
                store.transition_live_session_status("run-live-1", expected_statuses=("pausing",), new_status="paused")

                # 4. Raw secret message is rejected (400)
                code, _ = _http_json(
                    f"{base}/api/v1/runs/run-live-1/session/message",
                    "ctrl-tok",
                    "POST",
                    {"text": "Use key sk-1234567890abcdef1234"},
                    idem="m-sec",
                )
                self.assertEqual(code, 400)

                # 5. Clean message starts async turn (202), concurrent second message returns 409
                code, res = _http_json(
                    f"{base}/api/v1/runs/run-live-1/session/message",
                    "ctrl-tok",
                    "POST",
                    {"text": "Explain your change"},
                    idem="m-1",
                )
                self.assertEqual(code, 202)
                self.assertTrue(turn_started.wait(timeout=2))

                code2, _ = _http_json(
                    f"{base}/api/v1/runs/run-live-1/session/message",
                    "ctrl-tok",
                    "POST",
                    {"text": "Second concurrent"},
                    idem="m-2",
                )
                self.assertEqual(code2, 409)

                # Release turn and wait for paused state
                turn_gate.set()
                for _ in range(30):
                    code, evs = _http_json(f"{base}/api/v1/runs/run-live-1/session/events?after_seq=0", "read-tok")
                    if evs["session"]["status"] == "paused" and any(e.get("kind") == "agent_message" for e in evs["events"]):
                        break
                    time.sleep(0.05)
                self.assertEqual(evs["session"]["status"], "paused")
                self.assertTrue(any("Ack: Explain your change" in str(e.get("text", "")) for e in evs["events"]))

                # 6. Resume -> resume_requested
                code, r_res = _http_json(
                    f"{base}/api/v1/runs/run-live-1/session/resume",
                    "ctrl-tok",
                    "POST",
                    {"mode": "verify_now"},
                    idem="r-1",
                )
                self.assertEqual(code, 200)
                self.assertEqual(r_res["session"]["status"], "resume_requested")
                self.assertEqual(r_res["session"]["resume_mode"], "verify_now")

                # 7. Close cleans up workspace/gemini and transitions to closed
                code, c_res = _http_json(
                    f"{base}/api/v1/runs/run-live-1/session/close",
                    "ctrl-tok",
                    "POST",
                    {"requeue": False},
                    idem="c-1",
                )
                self.assertEqual(code, 200)
                self.assertEqual(c_res["session"]["status"], "closed")
                self.assertFalse((sdir / "workspace").exists())
                self.assertFalse((sdir / "gemini").exists())
            finally:
                server.stop()
                store.close()

    def test_close_dead_running_session_succeeds_when_lease_absent_or_run_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            store = StateStore(tmp_p / "state.db")
            journal = EventJournal(store)
            budgets = BudgetManager(store)
            profile = ProjectProfile(
                id="proj-x",
                mode="project",
                tracker=TrackerConfig(type="in_memory", board_id="b-1"),
                repos={"app": RepoConfig(alias="app", path=tmp_p, base="main")},
                models=ModelPolicy(worker="agy-worker"),
                budgets=BudgetPolicy(),
            )
            lease_state = {"held": True}
            service = ControlService(
                store=store,
                journal=journal,
                budgets=budgets,
                profiles=[profile],
                is_lease_held_fn=lambda bid, tk: lease_state["held"],
            )
            server = ControlHttpServer(
                service,
                tokens={"ctrl-tok": "control"},
                host="127.0.0.1",
                port=0,
            )
            host, port = server.start_background()
            base = f"http://{host}:{port}"
            try:
                store.upsert_run(
                    run_id="run-dead-1", project_id="proj-x", board_id="b-1", task_key="PX-20",
                    task_version=1, work_type="bug", complexity="low", status="running",
                )
                store.upsert_live_session(
                    run_id="run-dead-1", project_id="proj-x", board_id="b-1", task_key="PX-20",
                    task_version=1, provider="agy", status="running", interactive_supported=True,
                )

                # While lease is held, closing a running session is rejected with 409
                code, _ = _http_json(f"{base}/api/v1/runs/run-dead-1/session/close", "ctrl-tok", "POST", {}, idem="cd-1")
                self.assertEqual(code, 409)

                # Once lease is dead, operator can close the stuck running session cleanly
                lease_state["held"] = False
                code, res = _http_json(f"{base}/api/v1/runs/run-dead-1/session/close", "ctrl-tok", "POST", {}, idem="cd-2")
                self.assertEqual(code, 200)
                self.assertEqual(res["session"]["status"], "closed")
                self.assertEqual(store.get_run("run-dead-1")["status"], "failed")
            finally:
                server.stop()
                store.close()


if __name__ == "__main__":
    unittest.main()
