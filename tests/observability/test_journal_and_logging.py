import io
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from autofixer.observability.journal import EventJournal
from autofixer.observability.logging import configure_logging
from autofixer.observability.store import StateStore


class FailingSink:
    def emit(self, event):
        raise OSError("sink offline")


class RecordingSink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


class TestJournalAndLogging(unittest.TestCase):
    def test_structured_logging_redacts_secrets_and_exceptions(self):
        buf = io.StringIO()
        logger = configure_logging("INFO", stream=buf)
        try:
            raise RuntimeError("failed with Bearer sk-secret1234567890 and alice@example.com")
        except RuntimeError:
            logger.exception("call failed for +7 999 111-22-33", extra={"project": "demo", "stage": "llm"})
        record = json.loads(buf.getvalue().strip())
        self.assertEqual(record["project"], "demo")
        self.assertEqual(record["stage"], "llm")
        self.assertNotIn("111-22-33", record["msg"])
        self.assertNotIn("sk-secret1234567890", record["exc"])
        self.assertNotIn("alice@example.com", record["exc"])

    def test_journal_sqlite_wal_idempotency_sse_and_fail_safe_sinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                rec = RecordingSink()
                journal = EventJournal(store, component="worker", sinks=[FailingSink(), rec])
                sub, unsub = journal.subscribe()
                op = str(uuid4())

                e1 = journal.emit(
                    op,
                    "publish",
                    "confirmed",
                    {"branch": "repair/demo-1-v1", "api_token": "leak-me"},
                    project_id="demo",
                    task_key="DEMO-1",
                    task_version=1,
                    attempt=1,
                )
                # Identical re-emit is idempotent
                e2 = journal.emit(
                    op,
                    "publish",
                    "confirmed",
                    {"branch": "repair/demo-1-v1", "api_token": "leak-me"},
                    project_id="demo",
                    task_key="DEMO-1",
                    task_version=1,
                    attempt=1,
                )
                self.assertEqual(e1, e2)
                self.assertEqual(len(rec.events), 1)
                self.assertEqual(rec.events[0]["details"]["api_token"], "[REDACTED]")

                sse_event = sub.get_nowait()
                self.assertEqual(sse_event["event_id"], e1)
                unsub()

                # Conflicting details for same event identity must raise
                with self.assertRaises(ValueError):
                    journal.emit(
                        op,
                        "publish",
                        "confirmed",
                        {"branch": "repair/other"},
                        project_id="demo",
                        task_key="DEMO-1",
                        task_version=1,
                        attempt=1,
                    )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
