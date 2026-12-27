from pathlib import Path
import tempfile
import unittest

from autofixer.control.service import ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.messengers.base import MessengerGateway
from autofixer.messengers.telegram import TelegramBotAdapter
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore


class TestTelegramGateway(unittest.TestCase):
    def test_unauthorized_sender_ignored_and_authorized_commands_flow_through_control_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                journal = EventJournal(store, component="messenger")
                budgets = BudgetManager(store)
                created_tickets = []
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    intake_handler=lambda src, actor, proj, text: (created_tickets.append((proj, text)) or {"ticket_key": "PROJ-10", "project_id": proj}),
                )
                gateway = MessengerGateway(service, allowed_user_ids={"1001"}, allowed_chat_ids={"5001"})
                sent = []
                bot = TelegramBotAdapter(gateway, http_call=lambda method, payload: (sent.append((method, payload)) or {"ok": True}))

                # Unauthorized user is silently ignored
                res_unauth = bot.process_update(
                    {"message": {"message_id": 1, "from": {"id": 9999}, "chat": {"id": 5001}, "text": "/status"}}
                )
                self.assertIsNone(res_unauth)
                self.assertEqual(sent, [])

                # Authorized /status and /chatid with @bot suffix
                reply = bot.process_update(
                    {"message": {"message_id": 2, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/status@my_bot"}}
                )
                self.assertIn("Projects:", reply)
                cid_reply = bot.process_update(
                    {"message": {"message_id": 20, "from": {"id": 1001}, "chat": {"id": -100777}, "text": "/chatid"}}
                )
                self.assertIsNone(cid_reply)  # chat -100777 not in allowed_chat_ids={"5001"}
                cid_ok = bot.process_update(
                    {"message": {"message_id": 21, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/chatid"}}
                )
                self.assertIn("5001", cid_ok)

                # Authorized /task formalizes & creates ticket with PII redacted
                reply_task = bot.process_update(
                    {"message": {"message_id": 3, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/task billing Fix crash for user@example.com"}}
                )
                self.assertIn("PROJ-10", reply_task)
                self.assertNotIn("user@example.com", created_tickets[0][1])

                # Authorized inline approve button
                store.upsert_run(run_id="r1", project_id="billing", board_id="b1", task_key="PROJ-10", task_version=1, status="awaiting_approval")
                store.create_approval("ap-99", "r1", "billing", "feature_plan", {"plan": "do"})
                cb_reply = bot.process_update(
                    {"callback_query": {"id": "cb1", "from": {"id": 1001}, "message": {"chat": {"id": 5001}}, "data": "approve:ap-99"}}
                )
                self.assertIn("approved", cb_reply)
                self.assertEqual(store.get_approval("ap-99")["status"], "approved")

                # Two-step Telegram merge confirmation: merge_ask -> inline confirm/cancel buttons -> merge_cancel / merge_confirm
                from autofixer.core.models import DeliveryPolicy, ProjectProfile, RepoConfig, TrackerConfig
                from autofixer.vcs.hosting.base import PRStatus

                tg_merges: list[str] = []

                class _TgHost:
                    def get_pr_status(self, *, repo_cfg, pr_url):
                        return PRStatus(state="open", mergeable=True, merged=False, number=7, draft=False)

                    def merge_pr(self, *, repo_cfg, pr_url):
                        tg_merges.append(repo_cfg.alias)
                        return {"provider": "bitbucket", "number": 7, "state": "merged"}

                service.profiles["billing"] = ProjectProfile(
                    id="billing",
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    repos={
                        "api": RepoConfig(
                            alias="api",
                            path=Path(tmp) / "missing-api",
                            base="origin/master",
                            edit_paths=("src/**",),
                            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/api", target_branch="master"),
                        )
                    },
                )
                service.hosting_factory = lambda prov: _TgHost()
                store.upsert_run(
                    run_id="run-tg-merge",
                    project_id="billing",
                    board_id="b1",
                    task_key="PROJ-11",
                    task_version=1,
                    status="published",
                    branch="repair/proj-11-v1",
                    pr_urls={"api": "https://bitbucket.org/org/api/pull-requests/7"},
                )

                ask_reply = bot.process_update(
                    {"callback_query": {"id": "cb-m1", "from": {"id": 1001}, "message": {"chat": {"id": 5001}, "message_id": 88}, "data": "merge_ask:run-tg-merge"}}
                )
                self.assertIn("Подтвердить мердж", ask_reply)
                self.assertEqual(tg_merges, [])
                # Verify inline confirm/cancel buttons were sent
                last_send = [p for m, p in sent if m == "sendMessage"][-1]
                self.assertIn("reply_markup", last_send)
                cb_datas = [b["callback_data"] for b in last_send["reply_markup"]["inline_keyboard"][0]]
                self.assertEqual(cb_datas, ["merge_confirm:run-tg-merge", "merge_cancel:run-tg-merge"])

                cancel_reply = bot.process_update(
                    {"callback_query": {"id": "cb-m2", "from": {"id": 1001}, "message": {"chat": {"id": 5001}, "message_id": 89}, "data": "merge_cancel:run-tg-merge"}}
                )
                self.assertIn("отменён", cancel_reply)
                self.assertEqual(tg_merges, [])

                confirm_reply = bot.process_update(
                    {"callback_query": {"id": "cb-m3", "from": {"id": 1001}, "message": {"chat": {"id": 5001}, "message_id": 90}, "data": "merge_confirm:run-tg-merge"}}
                )
                self.assertIn("смерджены", confirm_reply)
                self.assertEqual(tg_merges, ["api"])
                self.assertEqual(store.get_run("run-tg-merge")["status"], "merged")

                # poll_once advances offset and handles updates cleanly
                def fake_poll_api(method, payload):
                    if method == "getUpdates":
                        return {
                            "ok": True,
                            "result": [
                                {"update_id": 41, "message": {"message_id": 10, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/status"}},
                                {"update_id": 42, "message": {"message_id": 11, "from": {"id": 9999}, "chat": {"id": 5001}, "text": "/status"}},
                            ],
                        }
                    sent.append((method, payload))
                    return {"ok": True}

                poller_bot = TelegramBotAdapter(gateway, http_call=fake_poll_api)
                next_off, processed = poller_bot.poll_once(offset=0, poll_timeout=1)
                self.assertEqual(next_off, 43)
                self.assertEqual(processed, 1)
                # Empty service messages and my_chat_member updates produce no noisy replies
                self.assertIsNone(bot.process_update({"message": {"message_id": 12, "from": {"id": 1001}, "chat": {"id": 5001}}}))
                self.assertIsNone(bot.process_update({"my_chat_member": {"chat": {"id": -100123, "type": "supergroup"}, "new_chat_member": {"status": "member"}}}))

                # A failing update must still advance offset so polling never enters an infinite retry storm
                def fake_failing_poll(method, payload):
                    if method == "getUpdates":
                        return {
                            "ok": True,
                            "result": [
                                {"update_id": 50, "message": {"message_id": 20, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/status"}},
                                {"update_id": 51, "message": {"message_id": 21, "from": {"id": 1001}, "chat": {"id": 5001}, "text": "/status"}},
                            ],
                        }
                    if payload.get("chat_id") == "5001" and len(sent) < 999:
                        raise RuntimeError("transient send failure")
                    return {"ok": True}

                failing_bot = TelegramBotAdapter(gateway, http_call=fake_failing_poll)
                next_off2, processed2 = failing_bot.poll_once(offset=43, poll_timeout=1)
                self.assertEqual(next_off2, 52)
                self.assertEqual(processed2, 0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
