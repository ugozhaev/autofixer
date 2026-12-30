from pathlib import Path
import tempfile
import unittest

from autofixer.control.health import ServiceDescriptor, ServiceHealthMonitor, discover_services
from autofixer.core.models import (
    DeliveryPolicy,
    McpServerConfig,
    ProjectProfile,
    RepoConfig,
    RunnerConfig,
    TrackerConfig,
)


class TestServiceHealthMonitor(unittest.TestCase):
    def _profiles(self, tmp: Path) -> list[ProjectProfile]:
        r1 = tmp / "r1"
        r2 = tmp / "r2"
        r1.mkdir()
        r2.mkdir()
        p_a = ProjectProfile(
            id="proj-a",
            repos={
                "api": RepoConfig(
                    alias="api",
                    path=r1,
                    delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket"),
                ),
                "web": RepoConfig(
                    alias="web",
                    path=r1,
                    delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", endpoint="https://git.example.test"),
                ),
            },
            tracker=TrackerConfig(
                board_id="vibe-1",
                type="vibe",
                endpoint="https://tracker.example.test/api/mcp",
                project="PRJ",
            ),
            runner=RunnerConfig(kind="docker"),
            mcp_servers=(McpServerConfig(name="helper-mcp", url="https://mcp.example.test/mcp"),),
        )
        p_b = ProjectProfile(
            id="proj-b",
            repos={
                "core": RepoConfig(
                    alias="core",
                    path=r2,
                    delivery=DeliveryPolicy(mode="local_only"),
                )
            },
            tracker=TrackerConfig(
                board_id="vibe-2",
                type="vibe",
                endpoint="https://tracker.example.test/api/mcp",
                project="PRJ2",
            ),
            runner=RunnerConfig(kind="docker"),
        )
        p_c = ProjectProfile(
            id="proj-c",
            repos={"self": RepoConfig(alias="self", path=r2)},
            tracker=TrackerConfig(board_id="gh-1", type="github", repo="org/repo"),
            runner=RunnerConfig(kind="docker"),
        )
        return [p_a, p_b, p_c]

    def test_discovery_deduplicates_shared_endpoints_and_maps_per_project(self):
        with tempfile.TemporaryDirectory() as tmp:
            profs = self._profiles(Path(tmp))
            discovered = discover_services(
                profs,
                proxy_url="http://127.0.0.1:7890",
                clickhouse_endpoint="http://127.0.0.1:8123",
            )
            by_name = {d.name: d for d in discovered}
            self.assertIn("Vibe", by_name)
            # Shared vibe endpoint deduplicated across proj-a and proj-b
            self.assertEqual(by_name["Vibe"].projects, ("proj-a", "proj-b"))
            self.assertEqual(by_name["GitHub"].projects, ("proj-c",))
            self.assertEqual(by_name["Bitbucket"].projects, ("proj-a",))
            self.assertEqual(by_name["Forgejo"].projects, ("proj-a",))
            self.assertEqual(by_name["helper-mcp"].projects, ("proj-a",))
            self.assertEqual(by_name["Docker"].projects, ("proj-a", "proj-b", "proj-c"))
            self.assertEqual(by_name["Proxy/VPN"].projects, ())
            self.assertEqual(by_name["ClickHouse"].projects, ())

    def test_probe_classification_redaction_and_summary_surfacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            profs = self._profiles(Path(tmp))
            calls: list[str] = []

            def fake_probe(d: ServiceDescriptor):
                calls.append(d.id)
                if d.subtype == "vibe":
                    return "auth_error", "HTTP 401 Bearer ghp_123456789012345678901234567890123456"
                if d.subtype == "forgejo":
                    return "unreachable", "connection refused"
                return "ok", "HTTP 200"

            mon = ServiceHealthMonitor(profs, probe_fn=fake_probe)
            # Before first refresh all services are unknown (non-blocking snapshot)
            snap0 = mon.snapshot()
            self.assertTrue(all(s["status"] == "unknown" for s in snap0["services"]))

            snap = mon.refresh()
            by_name = {s["name"]: s for s in snap["services"]}
            self.assertEqual(by_name["Vibe"]["status"], "auth_error")
            self.assertNotIn("ghp_1234567890", by_name["Vibe"]["detail"])
            self.assertEqual(by_name["Forgejo"]["status"], "unreachable")
            self.assertEqual(by_name["GitHub"]["status"], "ok")

            # Summary includes trackers (Vibe, GitHub) AND degraded hosting (Forgejo), omitting healthy Bitbucket/Docker
            summary_names = {s["name"] for s in mon.summary_services()}
            self.assertIn("Vibe", summary_names)
            self.assertIn("GitHub", summary_names)
            self.assertIn("Forgejo", summary_names)
            self.assertNotIn("Bitbucket", summary_names)

            # Disk health check is registered when state_dir is provided and surfaces in summary when degraded
            from unittest.mock import patch

            disk_mon = ServiceHealthMonitor(profs, state_dir=Path(tmp))
            with patch(
                "autofixer.control.health.check_disk_space",
                return_value={"ok": False, "checks": [], "detail": "state LOW (100 MB < 1024 MB)"},
            ):
                disk_mon._probe_fn = lambda d: (
                    disk_mon._default_probe(d) if d.subtype == "disk" else ("ok", "ok")
                )
                dsnap = disk_mon.refresh()
                d_by_id = {s["id"]: s for s in dsnap["services"]}
                self.assertIn("storage:disk", d_by_id)
                self.assertEqual(d_by_id["storage:disk"]["status"], "error")
                self.assertIn("storage:disk", {s["id"] for s in disk_mon.summary_services()})

            # Project-scoped refresh probes only proj-c services
            calls.clear()
            mon.refresh(project_id="proj-c")
            self.assertEqual(len(calls), 2)  # GitHub + Docker
            self.assertEqual([s["name"] for s in mon.services_for_project("proj-c")], ["GitHub", "Docker"])

    def test_transient_timeout_retries_once_without_flapping_to_unreachable(self):
        with tempfile.TemporaryDirectory() as tmp:
            profs = self._profiles(Path(tmp))
            attempts: dict[str, int] = {}

            def flaky_probe(d: ServiceDescriptor):
                attempts[d.subtype] = attempts.get(d.subtype, 0) + 1
                if d.subtype == "mcp" and attempts[d.subtype] == 1:
                    return "unreachable", "timed out"
                if d.subtype == "vibe":
                    return "auth_error", "HTTP 401"
                return "ok", "HTTP 200"

            mon = ServiceHealthMonitor(profs, probe_fn=flaky_probe, transient_retries=1, retry_delay_s=0.0)
            snap = mon.refresh()
            by_name = {s["name"]: s for s in snap["services"]}
            self.assertEqual(by_name["helper-mcp"]["status"], "ok")
            self.assertEqual(attempts["mcp"], 2)
            # Auth errors must not be retried as transient glitches
            self.assertEqual(by_name["Vibe"]["status"], "auth_error")
            self.assertEqual(attempts["vibe"], 1)


if __name__ == "__main__":
    unittest.main()
