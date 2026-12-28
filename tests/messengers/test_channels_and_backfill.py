import json
from pathlib import Path
import tempfile
import unittest

from autofixer.cli import make_intake_handler
from autofixer.control.service import ControlService
from autofixer.core.budgets import BudgetManager
from autofixer.core.models import ProjectProfile, RepoConfig, TrackerConfig
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.messengers.backfill import extract_telegram_text, import_telegram_export, normalize_export_chat_id
from autofixer.messengers.base import MessengerGateway
from autofixer.messengers.channels import (
    ChannelMatcher,
    is_resolution_hint,
    load_channel_rules_file,
    load_channel_rules_from_dict,
)
from autofixer.messengers.telegram import TelegramBotAdapter
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker


def _make_fake_provider(relevant: bool, confidence: float) -> FakeProvider:
    def _handler(prompt: str, _schema: dict) -> dict:
        data = json.loads(prompt.split("\nDATA\n", 1)[1])
        return {
            "context": data["context"],
            "relevant": relevant,
            "confidence": confidence,
            "reason": "matched topic" if relevant else "off topic",
        }

    return FakeProvider(_handler, name="fake", model="fake-fast")


def _sample_profile(tmp: Path, project_id: str, board_id: str) -> ProjectProfile:
    repo_dir = tmp / project_id
    repo_dir.mkdir(exist_ok=True)
    return ProjectProfile(
        id=project_id,
        repos={"app": RepoConfig(alias="app", path=repo_dir, edit_paths=("src/**",))},
        tracker=TrackerConfig(board_id=board_id, type="memory", project=project_id.upper(), labels=("autofix",)),
    )


class TestChannelsAndBackfill(unittest.TestCase):
    def test_channel_rules_validation_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "channels.toml"
            p.write_text(
                '[[telegram.channels]]\nid = "c1"\nchat_id = "-100999"\nproject_id = "svc"\n'
                'mode = "ticket"\nfilter_mode = "keywords"\ninclude_patterns = ["sync"]\n',
                encoding="utf-8",
            )
            rules = load_channel_rules_file(p)
            self.assertEqual(len(rules), 1)
            self.assertEqual(rules[0].id, "c1")

            link = Path(tmp) / "link.toml"
            link.symlink_to(p)
            with self.assertRaises(ValueError):
                load_channel_rules_file(link)

            with self.assertRaises(ValueError):
                load_channel_rules_from_dict(
                    {"telegram": {"channels": [{"id": "bad", "chat_id": "-1", "include_patterns": ["[unclosed"]}]}}
                )

    def test_watched_channel_isolation_filtering_ticket_creation_and_intake_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="messenger")
                budgets = BudgetManager(store)
                prof_a = _sample_profile(root, "service-a", "board-a")
                prof_b = _sample_profile(root, "service-b", "board-b")
                tr_a = InMemoryTracker(prof_a.tracker)
                tr_b = InMemoryTracker(prof_b.tracker)
                handler = make_intake_handler([prof_a, prof_b], {"board-a": tr_a, "board-b": tr_b})
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_a, prof_b],
                    intake_handler=handler,
                )

                rules = load_channel_rules_from_dict(
                    {
                        "telegram": {
                            "channels": [
                                {
                                    "id": "watch-a",
                                    "chat_id": "-1001234567890",
                                    "allow_any_sender": True,
                                    "project_id": "service-a",
                                    "mode": "ticket",
                                    "labels": ["autofix", "support"],
                                    "task_type": "Bug",
                                    "filter_mode": "keywords",
                                    "include_patterns": [r"\bcollector\b"],
                                    "exclude_patterns": [r"ignore-me"],
                                    "min_length": 10,
                                    "reply_to_message": True,
                                    "reply_template": "Accepted ({ref})",
                                },
                                {
                                    "id": "watch-b",
                                    "chat_id": "-1001234567890",
                                    "allow_any_sender": True,
                                    "project_id": "service-b",
                                    "mode": "ticket",
                                    "labels": ["autofix"],
                                    "filter_mode": "keywords",
                                    "include_patterns": [r"\bexporter\b"],
                                    "min_length": 10,
                                    "reply_to_message": True,
                                    "reply_template": "Queued {project}: {ref}",
                                },
                            ]
                        }
                    }
                )
                matcher = ChannelMatcher(rules)
                gateway = MessengerGateway(service, allowed_user_ids={"1001"}, channel_matcher=matcher)
                sent = []
                bot = TelegramBotAdapter(gateway, http_call=lambda m, p: (sent.append((m, p)) or {"ok": True}))

                # Non-admin control command is strictly ignored
                self.assertIsNone(
                    bot.process_update(
                        {"message": {"message_id": 1, "from": {"id": 8888}, "chat": {"id": -1001234567890}, "text": "/pause"}}
                    )
                )
                self.assertFalse(budgets.is_paused())
                self.assertEqual(sent, [])

                # Off-topic chatter and excluded messages are silently ignored
                self.assertIsNone(
                    bot.process_update(
                        {"message": {"message_id": 2, "from": {"id": 8888}, "chat": {"id": -1001234567890}, "text": "good morning everyone"}}
                    )
                )
                self.assertIsNone(
                    bot.process_update(
                        {"message": {"message_id": 3, "from": {"id": 8888}, "chat": {"id": -1001234567890}, "text": "collector ignore-me test"}}
                    )
                )

                # Bot sender is ignored even when text matches
                self.assertIsNone(
                    bot.process_update(
                        {"message": {"message_id": 4, "from": {"id": 7777, "is_bot": True}, "chat": {"id": -1001234567890}, "text": "collector failed on step 2"}}
                    )
                )

                # Non-admin matching report for service-a creates ticket & replies to exact message_id
                rep_a = bot.process_update(
                    {
                        "message": {
                            "message_id": 50,
                            "from": {"id": 8888},
                            "chat": {"id": -1001234567890},
                            "text": "The collector stops returning rows for page 3",
                        }
                    }
                )
                self.assertEqual(rep_a, "Accepted (SERVICE_A-1)")
                self.assertEqual(sent[-1][0], "sendMessage")
                self.assertEqual(sent[-1][1]["reply_to_message_id"], 50)
                t_a = tr_a.get_task("SERVICE_A-1")
                self.assertEqual(t_a.labels, ("autofix", "support"))

                # Second rule on the same chat routes exporter report to service-b
                rep_b = bot.process_update(
                    {
                        "message": {
                            "message_id": 51,
                            "from": {"id": 8888},
                            "chat": {"id": -1001234567890},
                            "caption": "The exporter timed out on CSV generation",
                        }
                    }
                )
                self.assertEqual(rep_b, "Queued service-b: SERVICE_B-1")
                self.assertEqual(len(tr_b.list_pending()), 1)

                # Admin /intake reply captures older message & deduplicates by original message_id
                rep_in1 = bot.process_update(
                    {
                        "message": {
                            "message_id": 60,
                            "from": {"id": 1001},
                            "chat": {"id": -1001234567890},
                            "text": "/intake service-a",
                            "reply_to_message": {"message_id": 12, "text": "Older report without keyword"},
                        }
                    }
                )
                self.assertEqual(rep_in1, "Accepted (SERVICE_A-2)")
                self.assertEqual(sent[-1][1]["reply_to_message_id"], 12)

                # Repeating /intake on the same replied message_id returns cached ticket without duplicate
                rep_in2 = bot.process_update(
                    {
                        "message": {
                            "message_id": 61,
                            "from": {"id": 1001},
                            "chat": {"id": -1001234567890},
                            "text": "/intake service-a",
                            "reply_to_message": {"message_id": 12, "text": "Older report without keyword"},
                        }
                    }
                )
                self.assertEqual(rep_in2, "Accepted (SERVICE_A-2)")
                self.assertEqual(len(tr_a.list_pending()), 2)
            finally:
                store.close()

    def test_hybrid_and_llm_channel_filtering(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                budgets = BudgetManager(store)
                fake = _make_fake_provider(relevant=True, confidence=0.88)
                catalog = ModelCatalog(
                    tiers={"fast-default": TierSpec(name="fast-default", provider="codex", model="m-fast")},
                    network=NetworkConfig(mode="direct"),
                )
                router = ModelRouter(catalog, lambda _t: fake, budgets=budgets)
                rules = load_channel_rules_from_dict(
                    {
                        "telegram": {
                            "channels": [
                                {
                                    "id": "hybrid-1",
                                    "chat_id": "-10055",
                                    "project_id": "svc",
                                    "mode": "inbox",
                                    "filter_mode": "hybrid",
                                    "include_patterns": [r"\bwidget\b"],
                                    "topic_description": "Issues with data collection widgets.",
                                    "confidence_threshold": 0.75,
                                }
                            ]
                        }
                    }
                )
                matcher = ChannelMatcher(rules, router=router)
                # Keyword hit skips LLM
                res_kw = matcher.match_chat("-10055", "widget fails to load data")
                self.assertTrue(res_kw.matched)
                self.assertEqual(len(fake.calls), 0)

                # Indirect phrasing triggers LLM fallback
                res_llm = matcher.match_chat("-10055", "data collection hangs on step 2")
                self.assertTrue(res_llm.matched)
                self.assertEqual(len(fake.calls), 1)

                # Per-project execution pause still allows intake filtering; global pause blocks it
                budgets.pause("svc", reason="intake-only")
                res_paused = matcher.match_chat("-10055", "data collection hangs on step 3")
                self.assertTrue(res_paused.matched)
                self.assertEqual(len(fake.calls), 2)
                budgets.pause(reason="global kill-switch")
                from autofixer.core.budgets import KillSwitchActive
                with self.assertRaises(KillSwitchActive):
                    matcher.match_chat("-10055", "data collection hangs on step 4")
            finally:
                store.close()

    def test_import_telegram_export_dry_run_apply_dedup_and_opt_in_reply(self):
        self.assertEqual(extract_telegram_text(["See ", {"type": "link", "text": "https://example.org"}, " now"]), "See https://example.org now")
        self.assertEqual(normalize_export_chat_id({"id": 110455, "type": "private_supergroup"}), "-100110455")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="messenger")
                budgets = BudgetManager(store)
                prof = _sample_profile(root, "service-a", "board-a")
                tr = InMemoryTracker(prof.tracker)
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof],
                    intake_handler=make_intake_handler([prof], {"board-a": tr}),
                )
                rules = load_channel_rules_from_dict(
                    {
                        "telegram": {
                            "channels": [
                                {
                                    "id": "hist-a",
                                    "chat_id": "-100110455",
                                    "project_id": "service-a",
                                    "mode": "ticket",
                                    "labels": ["autofix"],
                                    "filter_mode": "keywords",
                                    "include_patterns": [r"\bcollector\b"],
                                    "reply_template": "Accepted ({ref})",
                                }
                            ]
                        }
                    }
                )
                matcher = ChannelMatcher(rules)
                export_file = root / "result.json"
                export_file.write_text(
                    json.dumps(
                        {
                            "name": "Team Chat",
                            "type": "private_supergroup",
                            "id": 110455,
                            "messages": [
                                {"id": 1, "type": "service", "date": "2026-12-20T10:00:00", "text": "joined"},
                                {"id": 2, "type": "message", "date": "2026-12-01T10:00:00", "from": "Alice", "text": "collector old bug before since"},
                                {"id": 3, "type": "message", "date": "2026-12-25T10:00:00", "from": "Bob", "text": "just chatting here"},
                                {
                                    "id": 4,
                                    "type": "message",
                                    "date": "2026-12-26T12:00:00",
                                    "from": "Carol",
                                    "text": ["The ", {"type": "bold", "text": "collector"}, " failed for user@example.com"],
                                },
                                {
                                    "id": 5,
                                    "type": "message",
                                    "date": "2026-12-26T12:05:00",
                                    "from": "Dave",
                                    "reply_to_message_id": 4,
                                    "text": "Still reproducing on collector worker 2",
                                },
                                {
                                    "id": 6,
                                    "type": "message",
                                    "date": "2026-12-26T13:00:00",
                                    "from": "Eve",
                                    "text": "The collector crashed on empty payload",
                                },
                                {
                                    "id": 7,
                                    "type": "message",
                                    "date": "2026-12-26T13:10:00",
                                    "from": "Frank",
                                    "reply_to_message_id": 6,
                                    "text": "Поправил и выкатил на прод",
                                },
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

                # Dry run creates zero tickets and skips already-resolved thread (#6+#7) and reply (#5)
                dry = import_telegram_export(
                    export_path=export_file,
                    service=service,
                    matcher=matcher,
                    since="2026-12-20",
                    apply=False,
                )
                self.assertEqual(dry["matched"], 1)
                self.assertEqual(dry["skipped_resolved"], 1)
                self.assertEqual(dry["items"][0]["reply_count"], 1)
                self.assertEqual(dry["created"], 0)
                self.assertNotIn("user@example.com", dry["items"][0]["preview"])
                self.assertEqual(len(tr.list_pending()), 0)

                # Apply creates ticket silently by default (no sendMessage)
                sent = []
                bot = TelegramBotAdapter(
                    MessengerGateway(service, allowed_user_ids=set()),
                    http_call=lambda m, p: (sent.append((m, p)) or {"ok": True}),
                )
                first = import_telegram_export(
                    export_path=export_file,
                    service=service,
                    matcher=matcher,
                    since="2026-12-20",
                    apply=True,
                    reply=False,
                    bot_adapter=bot,
                )
                self.assertEqual(first["created"], 1)
                self.assertEqual(first["items"][0]["ticket_key"], "SERVICE_A-1")
                self.assertEqual(sent, [])

                # Re-running apply skips already imported item cleanly
                second = import_telegram_export(
                    export_path=export_file,
                    service=service,
                    matcher=matcher,
                    since="2026-12-20",
                    apply=True,
                    reply=True,
                    bot_adapter=bot,
                )
                self.assertEqual(second["created"], 0)
                self.assertEqual(second["already_imported"], 1)
                self.assertEqual(len(tr.list_pending()), 1)

                # Backfill populated chat_messages and linked SERVICE_A-1 to its source message
                ctx_bf = store.list_task_chat_context("service-a", "SERVICE_A-1", days=3650)
                self.assertTrue(len(ctx_bf["recent_resolution_messages"]) >= 1)
            finally:
                store.close()

    def test_watched_chat_buffer_thread_resolution_suppression_redaction_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store)
                budgets = BudgetManager(store)
                prof_a = _sample_profile(root, "service-a", "board-a")
                prof_b = _sample_profile(root, "service-b", "board-b")
                tr_a = InMemoryTracker(prof_a.tracker)
                tr_b = InMemoryTracker(prof_b.tracker)
                intake_fn = make_intake_handler([prof_a, prof_b], {"board-a": tr_a, "board-b": tr_b})
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_a, prof_b],
                    intake_handler=intake_fn,
                )
                rules = load_channel_rules_from_dict(
                    {
                        "telegram": {
                            "channels": [
                                {
                                    "id": "svc-a",
                                    "chat_id": "-100999",
                                    "allow_any_sender": True,
                                    "project_id": "service-a",
                                    "mode": "ticket",
                                    "filter_mode": "keywords",
                                    "include_patterns": [r"\bcollector\b"],
                                    "reply_to_message": True,
                                    "reply_template": "Accepted ({ref})",
                                },
                                {
                                    "id": "svc-b",
                                    "chat_id": "-100999",
                                    "allow_any_sender": True,
                                    "project_id": "service-b",
                                    "mode": "ticket",
                                    "filter_mode": "keywords",
                                    "include_patterns": [r"\bexporter\b"],
                                    "reply_to_message": False,
                                },
                            ]
                        }
                    }
                )
                gateway = MessengerGateway(service, allowed_user_ids={"1001"}, channel_matcher=ChannelMatcher(rules))
                sent = []
                bot = TelegramBotAdapter(gateway, http_call=lambda m, p: (sent.append((m, p)) or {"ok": True}))

                # 1) Old unlinked message is pruned automatically on next live insert
                store.record_chat_message(
                    platform="telegram",
                    chat_id="-100999",
                    message_id="1",
                    text="Very old resolved message",
                    project_ids=["service-a"],
                    is_resolution_hint=True,
                    created_at="2020-01-01T00:00:00Z",
                    prune=False,
                )

                # 2) Initial bug report creates SERVICE_A-1 and links message 100
                rep = bot.process_update(
                    {
                        "message": {
                            "message_id": 100,
                            "from": {"id": 8888, "username": "reporter1"},
                            "chat": {"id": -100999},
                            "text": "The collector drops last_seen filter results",
                        }
                    }
                )
                self.assertEqual(rep, "Accepted (SERVICE_A-1)")
                self.assertEqual(len(tr_a.list_pending()), 1)

                # 3) Developer reply with fix cue + keyword in tracked thread is buffered & redacted, NOT a duplicate ticket
                rep_fix = bot.process_update(
                    {
                        "message": {
                            "message_id": 101,
                            "from": {"id": 9999, "username": "dev1"},
                            "chat": {"id": -100999},
                            "text": "Починил collector и выкатил PR #42, token=secret999",
                            "reply_to_message": {"message_id": 100, "text": "The collector drops last_seen filter results"},
                        }
                    }
                )
                self.assertIsNone(rep_fix)
                self.assertEqual(len(tr_a.list_pending()), 1)

                # 4) Context for SERVICE_A-1 contains redacted thread reply; old 2020 message was pruned
                ctx1 = store.list_task_chat_context("service-a", "SERVICE_A-1")
                self.assertEqual(len(ctx1["thread_replies"]), 1)
                self.assertIn("PR #42", ctx1["thread_replies"][0]["text"])
                self.assertNotIn("secret999", ctx1["thread_replies"][0]["text"])
                self.assertTrue(ctx1["thread_replies"][0]["is_resolution_hint"])

                # 5) Another ticket in the same project (or shared chat) sees the resolution announcement in recent_resolution_messages
                ctx2 = store.list_task_chat_context("service-a", "SERVICE_A-99")
                self.assertEqual(ctx2["thread_replies"], [])
                self.assertEqual(len(ctx2["recent_resolution_messages"]), 1)
                self.assertEqual(ctx2["recent_resolution_messages"][0]["message_id"], "101")
                self.assertNotIn("Very old resolved message", str(ctx2))
            finally:
                store.close()

    def test_watched_channel_single_llm_route_chat_context_bot_reply_skip_and_passive_resolution(self):
        # Passive resolution forms are detected unless negated
        self.assertTrue(is_resolution_hint("исправлено"))
        self.assertTrue(is_resolution_hint("По фильтрам профилей должно быть исправлено, но нужно проверить."))
        self.assertFalse(is_resolution_hint("Баг всё ещё не исправлено в последнем релизе"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="messenger")
                budgets = BudgetManager(store)
                prof_a = _sample_profile(root, "service-a", "board-a")
                prof_b = _sample_profile(root, "service-b", "board-b")
                tr_a = InMemoryTracker(prof_a.tracker)
                tr_b = InMemoryTracker(prof_b.tracker)
                service = ControlService(
                    store=store,
                    journal=journal,
                    budgets=budgets,
                    profiles=[prof_a, prof_b],
                    intake_handler=make_intake_handler([prof_a, prof_b], {"board-a": tr_a, "board-b": tr_b}),
                )

                seen_payloads: list[dict] = []

                def _route_handler(prompt: str, _schema: dict) -> dict:
                    data = json.loads(prompt.split("\nDATA\n", 1)[1])
                    seen_payloads.append(data)
                    if "channels" in data:
                        return {
                            "context": data["context"],
                            "channel_id": "llm-b" if "export" in data["message"].lower() else "",
                            "confidence": 0.91,
                            "reason": "routed",
                        }
                    return {"context": data["context"], "relevant": False, "confidence": 0.9, "reason": "noise"}

                fake = FakeProvider(_route_handler, name="fake", model="fake-fast")
                catalog = ModelCatalog(
                    tiers={"fast-default": TierSpec(name="fast-default", provider="codex", model="m-fast")},
                    network=NetworkConfig(mode="direct"),
                )
                router = ModelRouter(catalog, lambda _t: fake, budgets=budgets)
                rules = load_channel_rules_from_dict(
                    {
                        "telegram": {
                            "channels": [
                                {
                                    "id": "llm-a",
                                    "chat_id": "-100777",
                                    "allow_any_sender": True,
                                    "project_id": "service-a",
                                    "mode": "ticket",
                                    "filter_mode": "llm",
                                    "topic_description": "Collector issues",
                                    "confidence_threshold": 0.75,
                                    "reply_template": "A ({ref})",
                                },
                                {
                                    "id": "llm-b",
                                    "chat_id": "-100777",
                                    "allow_any_sender": True,
                                    "project_id": "service-b",
                                    "mode": "ticket",
                                    "filter_mode": "llm",
                                    "topic_description": "Exporter issues",
                                    "confidence_threshold": 0.75,
                                    "reply_template": "B ({ref})",
                                },
                            ]
                        }
                    }
                )
                matcher = ChannelMatcher(rules, router=router, profiles={"service-a": prof_a, "service-b": prof_b})
                gateway = MessengerGateway(service, allowed_user_ids={"1001"}, channel_matcher=matcher)
                sent: list[tuple[str, dict]] = []
                bot = TelegramBotAdapter(gateway, http_call=lambda m, p: (sent.append((m, p)) or {"ok": True}))

                # 1) Prior message in chat is buffered (rejected by LLM in a single multi-channel call)
                res_note = bot.process_update(
                    {
                        "message": {
                            "message_id": 200,
                            "from": {"id": 8888, "username": "dev1"},
                            "chat": {"id": -100777},
                            "text": "Примечание по проверке фильтра для user@example.com",
                        }
                    }
                )
                self.assertIsNone(res_note)
                self.assertEqual(len(seen_payloads), 1)
                self.assertIn("channels", seen_payloads[0])

                # 2) Reply to a bot message is ignored without invoking LLM (and still recorded in chat_messages)
                res_bot_rep = bot.process_update(
                    {
                        "message": {
                            "message_id": 201,
                            "from": {"id": 1001, "username": "admin1"},
                            "chat": {"id": -100777},
                            "text": "Ошибочная классификация репозитория, это баг",
                            "reply_to_message": {
                                "message_id": 199,
                                "from": {"id": 5555, "is_bot": True},
                                "text": "A (SERVICE_A-9)",
                            },
                        }
                    }
                )
                self.assertIsNone(res_bot_rep)
                self.assertEqual(len(seen_payloads), 1)

                # 3) New message sees redacted recent_messages + reply_to_text and routes in a single LLM call
                res_bug = bot.process_update(
                    {
                        "message": {
                            "message_id": 202,
                            "from": {"id": 8888, "username": "reporter2"},
                            "chat": {"id": -100777},
                            "text": "CSV export hangs after row 1000",
                            "reply_to_message": {
                                "message_id": 200,
                                "from": {"id": 8888, "is_bot": False},
                                "text": "Примечание по проверке фильтра для user@example.com",
                            },
                        }
                    }
                )
                self.assertEqual(res_bug, "B (SERVICE_B-1)")
                self.assertEqual(len(seen_payloads), 2)
                chat_ctx = seen_payloads[1]["chat_context"]
                self.assertIn("reply_to_text", chat_ctx)
                self.assertNotIn("user@example.com", chat_ctx["reply_to_text"])
                self.assertTrue(len(chat_ctx["recent_messages"]) >= 1)
                self.assertNotIn("user@example.com", json.dumps(chat_ctx, ensure_ascii=False))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
