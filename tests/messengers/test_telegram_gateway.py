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

    def test_telegram_mini_app_launcher_menu_button_and_https_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                service = ControlService(
                    store=store,
                    journal=EventJournal(store, component="messenger"),
                    budgets=BudgetManager(store),
                )

                # Non-HTTPS URL is refused
                bad_gw = MessengerGateway(service, allowed_user_ids={"1001"}, webapp_url="http://127.0.0.1:8420")
                self.assertEqual(bad_gw.webapp_url, "")
                calls_bad = []
                bad_bot = TelegramBotAdapter(bad_gw, http_call=lambda m, p: (calls_bad.append((m, p)) or {"ok": True}))
                self.assertFalse(bad_bot.configure_menu_button())
                self.assertEqual(calls_bad, [])
                app_msg = bad_bot.process_update(
                    {"message": {"message_id": 1, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "/app"}}
                )
                self.assertIn("AUTOFIXER_TELEGRAM_WEBAPP_URL", app_msg)
                self.assertNotIn("reply_markup", calls_bad[-1][1])

                # Valid HTTPS URL configures chat menu button and attaches web_app inline buttons
                ok_url = "https://panel.example.test"
                ok_gw = MessengerGateway(service, allowed_user_ids={"1001"}, webapp_url=ok_url)
                self.assertEqual(ok_gw.webapp_url, ok_url)
                calls_ok = []
                ok_bot = TelegramBotAdapter(ok_gw, http_call=lambda m, p: (calls_ok.append((m, p)) or {"ok": True}))
                self.assertTrue(ok_bot.configure_menu_button())
                self.assertEqual(calls_ok[0][0], "setChatMenuButton")
                self.assertEqual(calls_ok[0][1]["menu_button"]["type"], "web_app")
                self.assertEqual(calls_ok[0][1]["menu_button"]["web_app"]["url"], ok_url)

                ok_bot.process_update(
                    {"message": {"message_id": 2, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "/app"}}
                )
                send_app = [p for m, p in calls_ok if m == "sendMessage"][-1]
                self.assertEqual(send_app["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"], ok_url)

                ok_bot.process_update(
                    {"message": {"message_id": 3, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "/start"}}
                )
                send_start = [p for m, p in calls_ok if m == "sendMessage"][-1]
                self.assertEqual(send_start["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"], ok_url)
            finally:
                store.close()

    def test_analyzer_first_private_messages_and_projectless_task_with_inline_disambiguation(self):
        import json
        from autofixer.cli import make_intake_handler
        from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, TrackerConfig
        from autofixer.llm.executor import NetworkConfig
        from autofixer.llm.providers import FakeProvider
        from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
        from autofixer.trackers.base import InMemoryTracker

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r1 = root / "r1"
            r2 = root / "r2"
            r1.mkdir()
            r2.mkdir()
            store = StateStore(root / "state.db")
            mp = ModelPolicy(low="fast", medium="fast", high="fast", reviewer="fast", triage="fast")
            p1 = ProjectProfile(
                id="billing",
                tracker=TrackerConfig(board_id="b1", type="memory", todo="TO DO", labels=("bill",)),
                repos={"app": RepoConfig("app", r1, edit_paths=("**",))},
                models=mp,
            )
            p2 = ProjectProfile(
                id="auth",
                tracker=TrackerConfig(board_id="b2", type="memory", todo="TO DO", labels=("auth",)),
                repos={"app": RepoConfig("app", r2, edit_paths=("**",))},
                models=mp,
            )
            t1 = InMemoryTracker(p1.tracker)
            t2 = InMemoryTracker(p2.tracker)

            cat = ModelCatalog(network=NetworkConfig(), tiers={"fast": TierSpec("fast", "fake", "m-fast")})

            def factory(_tier):
                def handle(prompt: str, schema: dict):
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    ctx = data["context"]
                    if "intent" in schema["properties"]:
                        txt = data["message"].lower()
                        if "invoice" in txt:
                            return {"context": ctx, "intent": "ticket", "project_id": "billing", "work_type": "bug", "complexity": "low", "confidence": 0.92, "rationale": "Биллинг"}
                        if "идея" in txt:
                            return {"context": ctx, "intent": "idea", "project_id": "", "work_type": "feature", "complexity": "low", "confidence": 0.90, "rationale": "Сырая идея"}
                        return {"context": ctx, "intent": "ambiguous", "project_id": "billing", "work_type": "needs_info", "complexity": "medium", "confidence": 0.40, "rationale": "Неясно"}
                    return {"context": ctx, "title": data["message"][:50], "description": data["message"], "work_type": "bug", "labels": []}

                return FakeProvider(handle)

            router = ModelRouter(cat, factory)
            service = ControlService(
                store=store,
                journal=EventJournal(store, component="messenger"),
                budgets=BudgetManager(store),
                profiles=[p1, p2],
                intake_handler=make_intake_handler([p1, p2], {"b1": t1, "b2": t2}, router=router),
                router=router,
            )
            gw = MessengerGateway(service, allowed_user_ids={"1001"})
            sent = []
            bot = TelegramBotAdapter(gw, http_call=lambda m, p: (sent.append((m, p)) or {"ok": True}))
            try:
                # 1. Plain private text -> confident ticket created and reported
                rep1 = bot.process_update(
                    {"message": {"message_id": 1, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "Invoice PDF crashes on zero tax"}}
                )
                self.assertIn("Создан тикет", rep1)
                self.assertIn("billing", rep1)
                self.assertEqual(len(t1.list_pending()), 1)

                # 2. Plain private text -> confident idea saved to inbox (no board ticket)
                rep2 = bot.process_update(
                    {"message": {"message_id": 2, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "Идея на будущее: добавить тёмную тему"}}
                )
                self.assertIn("Сохранено как идея", rep2)
                self.assertEqual(len(t1.list_pending()), 1)
                self.assertEqual(len(t2.list_pending()), 0)

                # 3. Project-less /task with ambiguous input -> inline project + idea buttons (<= 64 bytes)
                rep3 = bot.process_update(
                    {"message": {"message_id": 3, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "/task Что-то медленно работает"}}
                )
                self.assertIn("Уточни", rep3)
                last_msg = [p for m, p in sent if m == "sendMessage"][-1]
                all_btns = [b for row in last_msg["reply_markup"]["inline_keyboard"] for b in row]
                for b in all_btns:
                    self.assertLessEqual(len(b["callback_data"].encode("utf-8")), 64)
                auth_cb = [b["callback_data"] for b in all_btns if "auth" in b["text"]][0]

                # 4. Clicking inline project button creates ticket in auth and reports clearly
                rep4 = bot.process_update(
                    {"callback_query": {"id": "cb-r1", "from": {"id": 1001}, "message": {"chat": {"id": 1001}, "message_id": 3}, "data": auth_cb}}
                )
                self.assertIn("Создан тикет", rep4)
                self.assertIn("auth", rep4)
                self.assertEqual(len(t2.list_pending()), 1)

                # 5. Ambiguous private message -> clicking "Оставить как идею" keeps in inbox
                bot.process_update(
                    {"message": {"message_id": 4, "from": {"id": 1001}, "chat": {"id": 1001}, "text": "Странный случай без контекста"}}
                )
                last_msg2 = [p for m, p in sent if m == "sendMessage"][-1]
                all_btns2 = [b for row in last_msg2["reply_markup"]["inline_keyboard"] for b in row]
                idea_cb = [b["callback_data"] for b in all_btns2 if b["callback_data"].startswith("reject:")][0]
                rep5 = bot.process_update(
                    {"callback_query": {"id": "cb-r2", "from": {"id": 1001}, "message": {"chat": {"id": 1001}, "message_id": 4}, "data": idea_cb}}
                )
                self.assertIn("идея", rep5.lower())
                self.assertEqual(len(t2.list_pending()), 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
