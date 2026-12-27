from pathlib import Path
import tempfile
import unittest

from autofixer.core.lease import LocalLease
from autofixer.core.models import Task, TrackerConfig
from autofixer.trackers.base import InMemoryTracker, TrackerError
from autofixer.trackers.forgejo_issues import ForgejoIssuesTracker
from autofixer.trackers.github_issues import GitHubIssuesTracker
from autofixer.trackers.poller import MultiBoardPoller
from autofixer.trackers.vibe import VibeTracker, resolve_vibe_authorization


class FailingBoard(InMemoryTracker):
    def list_pending(self):
        raise TrackerError("board unreachable")


class TestTrackersAndPoller(unittest.TestCase):
    def test_parallel_poller_isolates_failing_board_and_backs_off(self):
        good = InMemoryTracker(TrackerConfig(board_id="good", type="memory"))
        good.seed(Task(board_id="good", key="GOOD-1", version=1, title="Bug", description="Fix", status="TO DO"))
        bad = FailingBoard(TrackerConfig(board_id="bad", type="memory"))
        now = [100.0]
        poller = MultiBoardPoller([good, bad], clock=lambda: now[0])

        res = poller.poll_once()
        self.assertEqual(len(res["good"]), 1)
        self.assertNotIn("bad", res)
        self.assertEqual(poller.health["bad"].consecutive_errors, 1)
        self.assertGreater(poller.health["bad"].backoff_until, now[0])

    def test_lease_prevents_double_claim_on_lockless_board(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = InMemoryTracker(TrackerConfig(board_id="gh", type="github"), optimistic_locking=False)
            t = Task(board_id="gh", key="GH-12", version=1, title="Bug", description="Desc", status="TO DO")
            board.seed(t)
            poller = MultiBoardPoller([board], lease_factory=lambda: LocalLease(Path(tmp) / "leases"))
            first = poller.claim_with_lease("gh", t)
            self.assertIsNotNone(first)
            claimed, lease, _ = first
            try:
                self.assertEqual(claimed.status, "IN PROGRESS")
                second = poller.claim_with_lease("gh", t)
                self.assertIsNone(second)
            finally:
                if lease:
                    lease.close()

    def test_vibe_github_forgejo_adapters_map_tasks_cleanly(self):
        vibe = VibeTracker(
            TrackerConfig(board_id="v1", type="vibe", project="DEMO"),
            transport=lambda tool, args: {
                "items": [{"key": "DEMO-5", "version": 2, "title": "Crash", "description": "Boom", "columnName": "TO DO"}]
            }
            if tool == "list_tasks"
            else {"task": {"key": "DEMO-5", "version": 3, "title": "Crash", "description": "Boom", "columnName": "IN PROGRESS"}},
        )
        vtasks = vibe.list_pending()
        self.assertEqual(vtasks[0].key, "DEMO-5")
        claimed = vibe.claim(vtasks[0], idempotency_key="idem-1")
        self.assertEqual(claimed.version, 3)

        gh = GitHubIssuesTracker(
            TrackerConfig(board_id="g1", type="github", repo="org/repo", todo="open", progress="in-progress"),
            http_call=lambda method, path, body: [{"number": 7, "title": "Issue 7", "body": "Text", "labels": []}]
            if method == "GET"
            else {"number": 7, "title": "Issue 7", "body": "Text", "labels": [{"name": "in-progress"}]},
        )
        gtasks = gh.list_pending()
        self.assertEqual(gtasks[0].key, "GH-7")

        fj = ForgejoIssuesTracker(
            TrackerConfig(board_id="f1", type="forgejo", endpoint="https://git.example.com", repo="org/repo"),
            http_call=lambda method, path, body: [{"number": 9, "title": "FJ 9", "body": "Body", "labels": []}],
        )
        self.assertEqual(fj.list_pending()[0].key, "FJ-9")

    def test_vibe_authorization_matches_only_exact_endpoint_from_codex_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            (home / ".codex/config.toml").write_text(
                '[mcp_servers.board]\nurl = "https://board.example.com/api/mcp"\n'
                '[mcp_servers.board.http_headers]\nAuthorization = "Bearer tok-xyz"\n',
                encoding="utf-8",
            )
            cfg_ok = TrackerConfig(board_id="v1", type="vibe", endpoint="https://board.example.com/api/mcp")
            self.assertEqual(resolve_vibe_authorization(cfg_ok, home=home), "Bearer tok-xyz")
            cfg_other = TrackerConfig(board_id="v2", type="vibe", endpoint="https://other.example.com/api/mcp")
            with self.assertRaises(TrackerError):
                resolve_vibe_authorization(cfg_other, home=home)

    def test_vibe_create_task_sends_schema_compliant_payload(self):
        captured = []

        def fake_transport(tool, args):
            captured.append((tool, args))
            return {
                "task": {
                    "key": "DEMO-42",
                    "version": 1,
                    "title": args["title"],
                    "description": args["description"],
                    "columnName": args["column"],
                    "labels": args.get("labelIds", []),
                    "type": args["type"],
                }
            }

        vibe = VibeTracker(
            TrackerConfig(board_id="v1", type="vibe", project="DEMO", team="Core", labels=("autofix",)),
            transport=fake_transport,
        )
        created = vibe.create_task(
            title="Sync crash",
            description="Details",
            labels=("autofix", "support"),
            task_type="Bug",
            idempotency_key="msg:telegram:-1001:55",
        )
        self.assertEqual(created.key, "DEMO-42")
        tool, payload = captured[0]
        self.assertEqual(tool, "create_task")
        self.assertEqual(payload["projectKey"], "DEMO")
        self.assertEqual(payload["teamId"], "Core")
        self.assertEqual(payload["labelIds"], ["autofix", "support"])
        self.assertEqual(payload["contentFormat"], "markdown")
        self.assertEqual(payload["idempotencyKey"], "msg:telegram:-1001:55")


if __name__ == "__main__":
    unittest.main()
