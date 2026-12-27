from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from autofixer.observability.journal import EventJournal
from autofixer.observability.sinks.clickhouse import ClickHouseSink
from autofixer.observability.sinks.otlp import OtlpSink
from autofixer.observability.sinks.sentry import SentryHook
from autofixer.observability.store import StateStore


class TestExternalSinks(unittest.TestCase):
    def test_clickhouse_spool_recovers_after_transient_outage_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            delivered = []
            fail_first = [True]

            def post(url, payload, headers):
                if fail_first[0]:
                    fail_first[0] = False
                    raise OSError("clickhouse down")
                delivered.append((url, payload.decode("utf-8")))

            ch = ClickHouseSink(
                spool_dir=root / "spool",
                url="http://127.0.0.1:8123",
                database="autofixer",
                table="events",
                http_post=post,
            )
            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="worker", sinks=[ch])
                # Emit succeeds locally in SQLite even while ClickHouse is down
                journal.emit(str(uuid4()), "publish", "confirmed", {"token": "secret-val", "ok": True}, project_id="p1")
                self.assertEqual(len(delivered), 0)
                self.assertEqual(len(store.list_events(project_id="p1")), 1)

                # Flush later delivers spooled sanitized event
                flushed = ch.flush()
                self.assertEqual(flushed, 1)
                self.assertNotIn("secret-val", delivered[0][1])
                self.assertIn("INSERT INTO autofixer.events", delivered[0][1])
            finally:
                store.close()

    def test_otlp_metadata_only_by_default_and_sentry_scrubs_secrets(self):
        otlp_payloads = []
        otlp = OtlpSink(
            endpoint="http://127.0.0.1:4318/v1/traces",
            include_sanitized_prompts=False,
            http_post=lambda url, payload, headers: otlp_payloads.append(payload),
        )
        otlp.emit(
            {
                "event_id": "e1",
                "run_id": "r1",
                "component": "llm",
                "project_id": "demo",
                "stage": "edit",
                "state": "confirmed",
                "details": {"provider": "claude", "model": "claude-opus", "input_tokens": 120, "output_tokens": 40, "prompt": "secret source"},
            }
        )
        span = otlp_payloads[0]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
        attr_keys = {a["key"] for a in span["attributes"]}
        self.assertIn("gen_ai.request.model", attr_keys)
        self.assertNotIn("gen_ai.prompt", attr_keys)

        sentry_events = []
        hook = SentryHook(
            "https://pub123@sentry.example.com/42",
            http_post=lambda url, payload, headers: sentry_events.append((url, payload)),
        )
        try:
            raise RuntimeError("crash with Bearer sk-topsecret123456 and bob@example.com")
        except RuntimeError as exc:
            ok = hook.capture_exception(exc, tags={"project": "demo"})
        self.assertTrue(ok)
        self.assertEqual(sentry_events[0][0], "https://sentry.example.com/api/42/store/")
        self.assertNotIn("sk-topsecret123456", sentry_events[0][1]["message"])
        self.assertNotIn("bob@example.com", sentry_events[0][1]["extra"]["traceback"])


if __name__ == "__main__":
    unittest.main()
