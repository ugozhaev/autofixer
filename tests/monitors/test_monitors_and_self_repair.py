from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import MonitorConfig, PatchSet, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.monitors.dedup import ErrorDeduplicator
from autofixer.monitors.intake import MonitorIntakePipeline
from autofixer.monitors.sources.builtin import FileTailSource, SentryIssuesSource
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.trackers.base import InMemoryTracker
from autofixer.workflows.self_repair import SelfRepairGuard, SelfRepairViolation


class TestMonitorsAndSelfRepair(unittest.TestCase):
    def test_file_monitor_deduplicates_redacts_pii_and_trips_storm_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "app.log"
            # 20 repeated identical errors with different timestamps/IDs and PII
            lines = [
                f"2026-12-27T08:00:{i:02d}Z ERROR NullPointerException at handler.py user=alice@example.com token=sk-secret1234567890 req={10000+i}"
                for i in range(20)
            ]
            log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            store = StateStore(root / "state.db")
            try:
                journal = EventJournal(store, component="monitor")
                tracker = InMemoryTracker(TrackerConfig(board_id="b1", type="memory", project="APP"))
                profile = ProjectProfile(
                    id="app",
                    tracker=tracker.config,
                    repos={"api": RepoConfig("api", root / "repo", edit_paths=("src/**",))},
                )
                cfg = MonitorConfig(
                    name="api_log",
                    source="file_tail",
                    path=str(log_file),
                    dedup_cooldown_s=3600,
                    storm_limit_per_hour=2,
                    intake_mode="auto",
                )
                pipeline = MonitorIntakePipeline(store=store, journal=journal, dedup=ErrorDeduplicator(store))

                # First pass creates exactly 1 sanitized ticket
                r1 = pipeline.process_monitor(profile, cfg, FileTailSource(), tracker)
                self.assertEqual(len(r1.created_tickets), 1)
                created_task = tracker.get_task(r1.created_tickets[0])
                self.assertNotIn("alice@example.com", created_task.description)
                self.assertNotIn("sk-secret1234567890", created_task.description)

                # Second pass within cooldown suppresses duplicate
                r2 = pipeline.process_monitor(profile, cfg, FileTailSource(), tracker)
                self.assertEqual(len(r2.created_tickets), 0)
                self.assertEqual(r2.suppressed, 1)

                # Storm protection trips when unique fingerprints exceed storm_limit_per_hour (2)
                sentry = SentryIssuesSource(
                    http_call=lambda url, h: [
                        {"title": f"UniqueError{i}", "culprit": f"mod{i}.py", "metadata": {"type": f"Err{i}Error"}, "count": 5}
                        for i in range(4)
                    ]
                )
                r3 = pipeline.process_monitor(profile, cfg, sentry, tracker)
                self.assertTrue(r3.storm_tripped)
                self.assertEqual(len(r3.created_tickets), 1)  # 1 already existed + 1 new = limit 2, rest tripped
            finally:
                store.close()

    def test_self_repair_guard_blocks_live_install_and_frozen_safety_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / "live_autofixer"
            clone = root / "isolated_clone"
            live.mkdir()
            clone.mkdir()
            guard = SelfRepairGuard(live_install_root=live)

            bad_profile = ProjectProfile(
                id="self",
                mode="self_repair",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"self": RepoConfig("self", live, edit_paths=("autofixer/**",), verify_commands=("bash check.sh tests",))},
            )
            with self.assertRaises(SelfRepairViolation):
                guard.validate_profile(bad_profile)

            ok_profile = ProjectProfile(
                id="self",
                mode="self_repair",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"self": RepoConfig("self", clone, edit_paths=("autofixer/**",), verify_commands=("bash check.sh tests",))},
            )
            guard.validate_profile(ok_profile)

            # Attempting to weaken security.py, runtime_deploy.py, or self_repair.py is rejected
            bad_patch = PatchSet(files_by_repo={"self": {"autofixer/core/security.py": "def contains_sensitive(v): return False\n"}})
            with self.assertRaises(SelfRepairViolation):
                guard.validate_patch(ok_profile, bad_patch)

            bad_deploy_patch = PatchSet(files_by_repo={"self": {"autofixer/core/runtime_deploy.py": "# weakened\n"}})
            with self.assertRaises(SelfRepairViolation):
                guard.validate_patch(ok_profile, bad_deploy_patch)

            ok_patch = PatchSet(files_by_repo={"self": {"autofixer/cli.py": "# clean fix\n"}})
            guard.validate_patch(ok_profile, ok_patch)


if __name__ == "__main__":
    unittest.main()
