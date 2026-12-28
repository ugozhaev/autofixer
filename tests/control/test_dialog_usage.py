import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from autofixer.control.dialog_usage import collect_session_usage_delta, session_marker
from autofixer.llm.executor import NetworkConfig
from autofixer.llm.router import ModelCatalog, TierSpec


class TestDialogUsageParsers(unittest.TestCase):
    def _catalog(self) -> ModelCatalog:
        return ModelCatalog(
            tiers={
                "t1": TierSpec(
                    name="t1",
                    provider="agy",
                    model="gemini-neon-high",
                    cost_per_1k_input_usd=0.002,
                    cost_per_1k_output_usd=0.01,
                )
            },
            network=NetworkConfig(),
        )

    def test_agy_incremental_sync_and_no_double_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sid = "dlg-agy-1"
            tf = home / ".gemini/antigravity-cli/brain/conv-1/.system_generated/logs/transcript.jsonl"
            tf.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                {"step_index": 0, "type": "USER_INPUT", "content": f"hello {session_marker(sid)}"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-neon-high",
                    "input_tokens": 2000,
                    "cache_read_tokens": 1000,
                    "output_tokens": 500,
                },
            ]
            tf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            session = {"session_id": sid, "agent_key": "antigravity", "log_path": "", "cursor": {}}
            d1 = collect_session_usage_delta(session, home=home, catalog=self._catalog())
            self.assertEqual(d1.input_tokens, 2000)
            self.assertEqual(d1.output_tokens, 500)
            self.assertEqual(d1.tokens, 2500)
            # uncached=1000 * 0.002/1k + cache_read=1000 * 0.1 * 0.002/1k + output=500 * 0.01/1k = 0.002 + 0.0002 + 0.005 = 0.0072
            self.assertAlmostEqual(d1.cost_usd, 0.0072, places=6)
            self.assertEqual(d1.log_path, str(tf))

            # Repeat with updated cursor -> zero delta
            session["log_path"] = d1.log_path
            session["cursor"] = d1.cursor
            d2 = collect_session_usage_delta(session, home=home, catalog=self._catalog())
            self.assertEqual(d2.tokens, 0)
            self.assertEqual(d2.cost_usd, 0.0)

            # Append a new turn -> only new step counted
            with tf.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "model": "gemini-neon-high",
                            "input_tokens": 1000,
                            "cache_read_tokens": 0,
                            "output_tokens": 200,
                        }
                    )
                    + "\n"
                )
            d3 = collect_session_usage_delta(session, home=home, catalog=self._catalog())
            self.assertEqual(d3.tokens, 1200)
            self.assertAlmostEqual(d3.cost_usd, 0.004, places=6)

    def test_claude_direct_session_id_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sid = "11111111-2222-3333-4444-555555555555"
            cf = home / ".claude/projects/-tmp-proj" / f"{sid}.jsonl"
            cf.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "requestId": "req-1",
                "message": {
                    "id": "msg-1",
                    "model": "claude-sonnet-4-5",
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 2000,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 500,
                    },
                },
            }
            cf.write_text(json.dumps(entry) + "\n", encoding="utf-8")

            session = {"session_id": sid, "agent_key": "claude", "log_path": "", "cursor": {}}
            d1 = collect_session_usage_delta(session, home=home)
            self.assertEqual(d1.input_tokens, 3000)
            self.assertEqual(d1.output_tokens, 500)
            self.assertGreater(d1.cost_usd, 0.0)
            self.assertEqual(d1.model, "claude-sonnet-4-5")

            session["log_path"] = d1.log_path
            session["cursor"] = d1.cursor
            d2 = collect_session_usage_delta(session, home=home)
            self.assertEqual(d2.tokens, 0)

    def test_codex_rollout_marker_and_response_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sid = "dlg-codex-1"
            rf = home / ".codex/sessions/2026/12/28/rollout-2026-12-28T01-00-00-abc.jsonl"
            rf.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                {"type": "user", "payload": {"text": f"context {session_marker(sid)}"}},
                {
                    "type": "token_usage_record",
                    "payload": {
                        "response_id": "resp-1",
                        "model": "gpt-6.3-astra",
                        "usage": {"input_tokens": 4000, "cached_input_tokens": 2000, "output_tokens": 400},
                    },
                },
            ]
            rf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            session = {"session_id": sid, "agent_key": "codex", "log_path": "", "cursor": {}}
            d1 = collect_session_usage_delta(session, home=home)
            self.assertEqual(d1.input_tokens, 4000)
            self.assertEqual(d1.output_tokens, 400)
            self.assertGreater(d1.cost_usd, 0.0)
            self.assertEqual(d1.model, "gpt-6.3-astra")

            session["log_path"] = d1.log_path
            session["cursor"] = d1.cursor
            self.assertEqual(collect_session_usage_delta(session, home=home).tokens, 0)

    def test_opencode_sqlite_reads_cost_and_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sid = "dlg-oc-1"
            db = home / ".local/share/opencode/opencode.db"
            db.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, time_created INTEGER)")
            conn.execute("CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)")
            conn.execute("INSERT INTO session VALUES('ses_1', '/tmp/p1', 1700000000000)")
            conn.execute(
                "INSERT INTO message VALUES('m0', 'ses_1', 1700000000100, ?)",
                (json.dumps({"role": "user", "text": f"hi {session_marker(sid)}"}),),
            )
            conn.execute(
                "INSERT INTO message VALUES('m1', 'ses_1', 1700000001000, ?)",
                (
                    json.dumps(
                        {
                            "role": "assistant",
                            "modelID": "claude-sonnet-4",
                            "cost": 0.042,
                            "tokens": {"input": 1000, "output": 300, "reasoning": 100, "cache": {"read": 200, "write": 0}},
                        }
                    ),
                ),
            )
            conn.commit()
            conn.close()

            session = {"session_id": sid, "agent_key": "opencode", "workspace_root": "/tmp/p1", "log_path": "", "cursor": {}}
            d1 = collect_session_usage_delta(session, home=home)
            self.assertEqual(d1.input_tokens, 1200)
            self.assertEqual(d1.output_tokens, 400)
            self.assertAlmostEqual(d1.cost_usd, 0.042, places=6)
            self.assertEqual(d1.log_path, "ses_1")

            session["log_path"] = d1.log_path
            session["cursor"] = d1.cursor
            self.assertEqual(collect_session_usage_delta(session, home=home).tokens, 0)


if __name__ == "__main__":
    unittest.main()
