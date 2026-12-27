from pathlib import Path
import os
import tempfile
import unittest

from autofixer.cli import build_observability_sinks, main as cli_main
from autofixer.observability.sinks.clickhouse import ClickHouseSink
from autofixer.observability.sinks.otlp import OtlpSink


class TestCliWiring(unittest.TestCase):
    def test_build_observability_sinks_respects_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["TEST_AF_SENTRY_DSN"] = "https://pub@sentry.example.com/1"
            try:
                sinks, sentry = build_observability_sinks(
                    {
                        "observability": {
                            "clickhouse": {"enabled": True, "url": "http://127.0.0.1:8123", "database": "autofixer", "table": "events"},
                            "otlp": {"enabled": True, "endpoint": "http://127.0.0.1:4318/v1/traces"},
                            "sentry": {"enabled": True, "dsn_env": "TEST_AF_SENTRY_DSN"},
                        }
                    },
                    Path(tmp),
                )
                self.assertEqual(len(sinks), 2)
                self.assertIsInstance(sinks[0], ClickHouseSink)
                self.assertIsInstance(sinks[1], OtlpSink)
                self.assertIsNotNone(sentry)
            finally:
                os.environ.pop("TEST_AF_SENTRY_DSN", None)

    def test_cli_status_and_validate_profile(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            rc1 = cli_main(["validate-profile", "--profile", str(root / "examples/profile.single-repo.toml")])
            rc2 = cli_main(["status", "--profile", str(root / "examples/profile.single-repo.toml"), "--state-dir", tmp])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)


if __name__ == "__main__":
    unittest.main()
