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
