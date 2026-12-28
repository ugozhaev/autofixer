import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from autofixer.core.budgets import BudgetManager
from autofixer.core.models import ModelPolicy, ProjectProfile, RepoConfig, Task, TrackerConfig
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.providers import FakeProvider
from autofixer.llm.router import ModelCatalog, ModelRouter, TierSpec
from autofixer.messengers.telegram_mcp import (
    AllowedTelegramChat,
    ChatMessageRecord,
    TelegramMcpService,
    create_telegram_mcp_http_server,
    load_telegram_mcp_config,
)
from autofixer.observability.store import StateStore, extract_chat_message_refs
from autofixer.vcs.workspace import git_run, open_multi_repo_workspace
from autofixer.workflows.auditor import TicketAuditor


class _FakeTelegramBackend:
    def __init__(self, messages_by_chat: dict[str, list[ChatMessageRecord]]):
        self.by_chat = {
            cid: {m.message_id: m for m in msgs}
            for cid, msgs in messages_by_chat.items()
        }

    def get_messages(self, chat_id: str, message_ids: list[int]) -> list[ChatMessageRecord]:
        pool = self.by_chat.get(chat_id, {})
        return [pool[mid] for mid in message_ids if mid in pool]

    def get_replies(self, chat_id: str, root_message_id: int, *, limit: int = 80) -> list[ChatMessageRecord]:
        pool = self.by_chat.get(chat_id, {})
        return [
            pool[mid]
            for mid in sorted(pool)
            if pool[mid].reply_to_message_id == root_message_id
        ][:limit]

    def get_context_around(
        self,
        chat_id: str,
        message_id: int,
        *,
        before: int = 15,
        after: int = 30,
    ) -> list[ChatMessageRecord]:
        pool = self.by_chat.get(chat_id, {})
        ordered_ids = sorted(pool)
        prev_ids = [m for m in ordered_ids if m < message_id][-before:] if before > 0 else []
        anchor = [message_id] if message_id in pool else []
        next_ids = [m for m in ordered_ids if m > message_id][:after] if after > 0 else []
        return [pool[m] for m in prev_ids + anchor + next_ids]

    def search_chat(
        self,
        chat_id: str,
        query: str,
        *,
        limit: int = 30,
        min_id: int = 0,
        max_id: int = 0,
    ) -> list[ChatMessageRecord]:
        pool = self.by_chat.get(chat_id, {})
        q = query.lower()
        out = []
        for mid in sorted(pool):
            if min_id and mid <= min_id:
                continue
            if max_id and mid >= max_id:
                continue
            if q in pool[mid].text.lower():
                out.append(pool[mid])
        return out[:limit]

    def close(self) -> None:
        return


def _rpc_post(url: str, payload: dict, *, token: str = "") -> tuple[int, dict, dict]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, dict(resp.headers.items()), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, dict(exc.headers.items()), json.loads(raw) if raw else {}


class TestTelegramMcpAndChatThreads(unittest.TestCase):
    def test_config_validation_and_http_mcp_allowlist_thread_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "tg-mcp.toml"
            cfg_path.write_text(
                'schema_version = 1\n'
                '[server]\nhost = "127.0.0.1"\nport = 8425\ntoken_env = "TEST_TG_TOK"\n'
                '[[allowed_chats]]\nchat_id = "-100111"\nlabel = "Dev Support"\ndescription = "Main support chat"\n',
                encoding="utf-8",
            )
            cfg = load_telegram_mcp_config(cfg_path)
            self.assertEqual(len(cfg.allowed_chats), 1)
            self.assertEqual(cfg.allowed_chats[0].chat_id, "-100111")

            bad_cfg = Path(tmp) / "bad.toml"
            bad_cfg.write_text("schema_version = 1\n[server]\nport = 8425\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_telegram_mcp_config(bad_cfg)

        backend = _FakeTelegramBackend(
            {
                "-100111": [
                    ChatMessageRecord("-100111", 100, "2026-12-27T10:00:00Z", "sup1", "Report: task_id=555111, user email a@b.com"),
                    ChatMessageRecord("-100111", 101, "2026-12-27T10:02:00Z", "dev1", "Checking token=secret_value_12345", reply_to_message_id=100),
                    ChatMessageRecord("-100111", 102, "2026-12-27T10:04:00Z", "dev2", "Unrelated non-reply follow-up: also check group vk.com/demo"),
                    ChatMessageRecord("-100111", 103, "2026-12-27T10:06:00Z", "dev1", "Nested reply: fixed and deployed", reply_to_message_id=101),
                ],
                "-100999": [
                    ChatMessageRecord("-100999", 1, "2026-12-27T10:00:00Z", "private", "Private DM content"),
                ],
            }
        )
        svc = TelegramMcpService(
            (AllowedTelegramChat(chat_id="-100111", label="Dev Support", description="Main support chat"),),
            backend,
        )
        httpd = create_telegram_mcp_http_server(svc, host="127.0.0.1", port=0, bearer_token="test-bearer-tok")
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

            # Missing/invalid bearer rejected with 401
            code_unauth, _, _ = _rpc_post(f"{base}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            self.assertEqual(code_unauth, 401)
            code_bad, _, _ = _rpc_post(f"{base}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, token="wrong")
            self.assertEqual(code_bad, 401)

            # Initialize & list tools
            code_init, hdrs, init_res = _rpc_post(
                f"{base}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, token="test-bearer-tok"
            )
            self.assertEqual(code_init, 200)
            self.assertIn("protocolVersion", init_res["result"])
            self.assertTrue(any(k.lower() == "mcp-session-id" for k in hdrs))

            _, _, list_res = _rpc_post(
                f"{base}/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, token="test-bearer-tok"
            )
            tool_names = {item["name"] for item in list_res["result"]["tools"]}
            self.assertEqual(
                tool_names,
                {"tg_list_allowed_chats", "tg_get_messages", "tg_get_thread", "tg_get_context_around", "tg_search_chat"},
            )
            self.assertTrue(all(item["annotations"]["readOnlyHint"] for item in list_res["result"]["tools"]))

            # Disallowed chat is rejected
            _, _, denied = _rpc_post(
                f"{base}/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "tg_get_messages", "arguments": {"chat_id": "-100999", "message_ids": [1]}},
                },
                token="test-bearer-tok",
            )
            self.assertTrue(denied["result"]["isError"])
            self.assertIn("allowlist", denied["result"]["content"][0]["text"])

            # tg_get_thread walks UP from nested reply 103 to root 100 and redacts secrets/PII
            _, _, thread_res = _rpc_post(
                f"{base}/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "tg_get_thread", "arguments": {"chat_id": "Dev Support", "message_id": 103}},
                },
                token="test-bearer-tok",
            )
            self.assertFalse(thread_res["result"]["isError"])
            tdata = thread_res["result"]["structuredContent"]
            self.assertEqual(tdata["root_message_id"], 100)
            self.assertEqual([m["message_id"] for m in tdata["messages"]], [100, 101, 103])
            joined_txt = "\n".join(m["text"] for m in tdata["messages"])
            self.assertNotIn("a@b.com", joined_txt)
            self.assertNotIn("secret_value_12345", joined_txt)
            self.assertIn("task_id=555111", joined_txt)

            # tg_get_context_around captures non-reply follow-up 102
            _, _, ctx_res = _rpc_post(
                f"{base}/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "tg_get_context_around", "arguments": {"chat_id": "-100111", "message_id": 100, "before": 0, "after": 5}},
                },
                token="test-bearer-tok",
            )
            ctx_ids = [m["message_id"] for m in ctx_res["result"]["structuredContent"]["messages"]]
            self.assertEqual(ctx_ids, [100, 101, 102, 103])

            # tg_search_chat finds message by text
            _, _, srch_res = _rpc_post(
                f"{base}/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "tg_search_chat", "arguments": {"chat_id": "-100111", "query": "vk.com/demo"}},
                },
                token="test-bearer-tok",
            )
            self.assertEqual([m["message_id"] for m in srch_res["result"]["structuredContent"]["messages"]], [102])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_chat_message_refs_full_thread_context_and_auditor_receives_chat_updates(self):
        refs = extract_chat_message_refs(
            "Серия обращений (#48196, #48200) и ссылка https://t.me/c/1104552775/48219 плюс повтор #48200"
        )
        self.assertEqual(refs, ("48196", "48200", "48219"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = StateStore(root / "state.db")
            try:
                long_tail = "Подробное описание бага " * 20 + "КОНЕЦ_СООБЩЕНИЯ_48196"
                store.record_chat_message(
                    platform="telegram",
                    chat_id="-100111",
                    message_id="48196",
                    text=long_tail,
                    author="support",
                    project_ids=["p1"],
                    created_at="2026-12-27T10:00:00Z",
                    prune=False,
                )
                store.record_chat_message(
                    platform="telegram",
                    chat_id="-100111",
                    message_id="48197",
                    reply_to_message_id="48196",
                    text="task_id=998877, проверили и выкатили фикс",
                    author="dev",
                    project_ids=["p1"],
                    is_resolution_hint=True,
                    created_at="2026-12-27T10:05:00Z",
                    prune=False,
                )
                # Reference the reply #48197 -> must walk UP to #48196 and keep full untruncated text
                ctx = store.list_task_chat_context("p1", "THP-771", referenced_message_ids=("48197",))
                mids = [m["message_id"] for m in ctx["thread_replies"]]
                self.assertEqual(mids, ["48196", "48197"])
                self.assertIn("КОНЕЦ_СООБЩЕНИЯ_48196", ctx["thread_replies"][0]["text"])

                # TicketAuditor passes chat_updates into prompt body
                repo = root / "app"
                repo.mkdir()
                git_run(repo, "init", "-b", "main")
                (repo / "src").mkdir()
                (repo / "src/a.py").write_text("x = 1\n", encoding="utf-8")
                git_run(repo, "add", "-A")
                git_run(repo, "commit", "-m", "init")
                profile = ProjectProfile(
                    id="p1",
                    repos={"app": RepoConfig(alias="app", path=repo, edit_paths=("src/**",))},
                    tracker=TrackerConfig(board_id="b1", type="memory"),
                    models=ModelPolicy(triage="fast-default"),
                )
                seen_bodies: list[dict] = []

                def _fake_audit(prompt, _schema):
                    body = json.loads(prompt.split("\nDATA\n", 1)[1])
                    seen_bodies.append(body)
                    return {
                        "context": body["context"],
                        "status": "already_done",
                        "confidence": 0.95,
                        "rationale": "Confirmed via chat thread",
                        "evidence_commits": [],
                        "evidence_paths": [],
                        "remaining_scope": "",
                        "recommended_complexity": "low",
                    }

                catalog = ModelCatalog(
                    tiers={"fast-default": TierSpec(name="fast-default", provider="codex", model="m-fast")},
                    network=NetworkConfig(mode="direct"),
                )
                router = ModelRouter(catalog, lambda _t: FakeProvider(_fake_audit), budgets=BudgetManager(store))
                auditor = TicketAuditor(router)
                task = Task(board_id="b1", key="THP-771", version=1, title="Bug #48197", description="Check #48197", status="TO DO")
                with open_multi_repo_workspace(profile, task.key, task.version) as ws:
                    rep = auditor.audit(profile, task, ws, ws.files_by_repo(), run_id="r1", chat_updates=ctx)
                self.assertEqual(rep.verdict.status, "already_done")
                self.assertEqual(len(seen_bodies[0]["chat_updates"]["thread_replies"]), 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
