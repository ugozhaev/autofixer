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
                self.assertEqual(claimed.status, "TO DO")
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

    def test_vibe_assignee_filter_and_auto_team_resolution(self):
        calls = []

        def fake_transport(tool, args):
            calls.append((tool, args))
            if tool == "list_tasks":
                return {"items": [{"key": "DEMO-1", "version": 1, "title": "My bug", "columnName": "TO DO"}]}
            if tool == "get_project":
                return {"key": "DEMO", "teams": [{"id": "t1", "name": "General"}]}
            if tool == "create_task":
                return {"task": {"key": "DEMO-2", "version": 1, "title": args["title"], "columnName": "TO DO"}}
            return {}

        vibe = VibeTracker(
            TrackerConfig(board_id="v1", type="vibe", project="DEMO", create_team="TeamCreate", assignee="me"),
            transport=fake_transport,
        )
        tasks = vibe.list_pending()
        self.assertEqual(len(tasks), 1)
        list_calls = [args for tool, args in calls if tool == "list_tasks"]
        self.assertEqual(
            list_calls[0],
            {"projectKey": "DEMO", "columnCategory": ["TODO"], "sort": "createdDesc", "limit": 100, "assigneeId": "me"},
        )

        created = vibe.create_task(title="New bug", description="Details", idempotency_key="idem-assignee-1")
        self.assertEqual(created.key, "DEMO-2")
        create_call = [args for tool, args in calls if tool == "create_task"][0]
        self.assertEqual(create_call["teamId"], "TeamCreate")
        self.assertEqual(create_call["assigneeId"], "me")

    def test_vibe_nine_column_mapping_and_four_column_team_fallback(self):
        def transport(tool, args):
            if tool == "get_project" and args.get("section") == "columns":
                return {
                    "byTeam": [
                        {
                            "team": {"id": "t-full", "name": "Full9"},
                            "columns": [
                                {"name": c}
                                for c in (
                                    "Не размечено",
                                    "Отложено",
                                    "В очереди",
                                    "В работе",
                                    "На ревью",
                                    "На исправлении",
                                    "На мердже",
                                    "Готово",
                                    "Требует внимания",
                                )
                            ],
                        },
                        {
                            "team": {"id": "t-basic", "name": "Basic4"},
                            "columns": [{"name": c} for c in ("TO DO", "IN PROGRESS", "Отложено", "DONE")],
                        },
                    ]
                }
            if tool == "get_project" and args.get("section") == "labels":
                return {"labels": [{"name": "vk"}, {"name": "js"}]}
            if tool == "list_tasks" and args.get("columnCategory") == ["TODO"]:
                return {
                    "items": [
                        {"key": "DEMO-B1", "version": 1, "title": "Ready", "columnName": "В очереди"},
                        {"key": "DEMO-U1", "version": 1, "title": "Raw", "columnName": "Не размечено"},
                    ]
                }
            return {}

        vibe = VibeTracker(
            TrackerConfig(board_id="v9", type="vibe", project="DEMO", assignee="me"),
            transport=transport,
            discover_columns=True,
        )
        # 1-to-1 exact 9 columns for Full9 team
        self.assertEqual(vibe.resolve_column_for_stage("unlabeled", team="Full9"), "Не размечено")
        self.assertEqual(vibe.resolve_column_for_stage("deferred", team="Full9"), "Отложено")
        self.assertEqual(vibe.resolve_column_for_stage("ready", team="Full9"), "В очереди")
        self.assertEqual(vibe.resolve_column_for_stage("in_progress", team="Full9"), "В работе")
        self.assertEqual(vibe.resolve_column_for_stage("in_review", team="Full9"), "На ревью")
        self.assertEqual(vibe.resolve_column_for_stage("fixing", team="Full9"), "На исправлении")
        self.assertEqual(vibe.resolve_column_for_stage("ready_to_merge", team="Full9"), "На мердже")
        self.assertEqual(vibe.resolve_column_for_stage("done", team="Full9"), "Готово")
        self.assertEqual(vibe.resolve_column_for_stage("needs_attention", team="Full9"), "Требует внимания")
        # Safe fallback for Basic4 team without VALIDATION failures
        self.assertEqual(vibe.resolve_column_for_stage("deferred", team="Basic4"), "Отложено")
        self.assertEqual(vibe.resolve_column_for_stage("in_review", team="Basic4"), "IN PROGRESS")
        self.assertEqual(vibe.resolve_column_for_stage("needs_attention", team="Basic4"), "Отложено")
        self.assertEqual(vibe.resolve_column_for_stage("done", team="Basic4"), "DONE")
        # Queue polling prioritizes В очереди ahead of Не размечено and skips Отложено
        pending = vibe.list_pending()
        self.assertEqual([t.key for t in pending], ["DEMO-B1", "DEMO-U1"])
        self.assertEqual(vibe.list_project_labels(), ("vk", "js"))

        # Single-team Vibe response returns top-level columns + selectedTeam without byTeam
        def single_team_transport(tool, args):
            if tool == "get_project" and args.get("section") == "columns":
                return {
                    "selectedTeam": {"id": "t-dev", "name": "Разработка"},
                    "columns": [
                        {"name": "TO DO", "category": "TODO"},
                        {"name": "IN PROGRESS", "category": "IN_PROGRESS"},
                        {"name": "НА ДОРАБОТКЕ", "category": "IN_PROGRESS"},
                        {"name": "CODE REVIEW", "category": "IN_PROGRESS"},
                        {"name": "DONE", "category": "DONE"},
                    ],
                }
            return {}

        vibe_single = VibeTracker(
            TrackerConfig(board_id="v1", type="vibe", project="SINGLE", assignee="me"),
            transport=single_team_transport,
            discover_columns=True,
        )
        self.assertEqual(vibe_single.resolve_column_for_stage("deferred", team="Разработка"), "")
        self.assertEqual(vibe_single.resolve_column_for_stage("in_review", team="Разработка"), "CODE REVIEW")
        self.assertEqual(vibe_single.resolve_column_for_stage("needs_attention", team="Разработка"), "НА ДОРАБОТКЕ")
        self.assertEqual(vibe_single.resolve_column_for_stage("done", team="Разработка"), "DONE")

        # GitHub & Forgejo resolve assignee="me" via /user and cache login
        gh_calls = []

        def gh_http(method, path, body):
            gh_calls.append((method, path, body))
            if path == "/user":
                return {"login": "octocat"}
            if path.startswith("/repos/org/app/issues?"):
                return [{"number": 7, "title": "GH bug", "body": "", "state": "open", "assignee": {"login": "octocat"}, "labels": []}]
            if method == "POST" and path == "/repos/org/app/issues":
                return {"number": 8, "title": body["title"], "body": body["body"], "state": "open", "assignee": {"login": "octocat"}, "labels": []}
            return {}

        gh = GitHubIssuesTracker(TrackerConfig(board_id="gh-me", type="github", repo="org/app", assignee="me"), http_call=gh_http)
        gh_tasks = gh.list_pending()
        self.assertEqual([t.key for t in gh_tasks], ["GH-7"])
        self.assertIn("assignee=octocat", gh_calls[1][1])
        gh.create_task(title="Created", description="Body")
        self.assertEqual(gh_calls[2][2]["assignees"], ["octocat"])
        # /user was called only once (cached)
        self.assertEqual(sum(1 for _, p, _ in gh_calls if p == "/user"), 1)

        fj_calls = []

        def fj_http(method, path, body):
            fj_calls.append((method, path, body))
            if path == "/user":
                return {"username": "devuser"}
            if path.startswith("/repos/org/app/issues?"):
                return [{"number": 3, "title": "FJ bug", "body": "", "state": "open", "assignee": {"username": "devuser"}, "labels": []}]
            return {}

        fj = ForgejoIssuesTracker(TrackerConfig(board_id="fj-me", type="forgejo", endpoint="https://fj.test", repo="org/app", assignee="me"), http_call=fj_http)
        self.assertEqual([t.key for t in fj.list_pending()], ["FJ-3"])
        self.assertIn("assignee=devuser", fj_calls[1][1])

    def test_trackers_hydrate_created_at_and_comments_on_get_task_only(self):
        vibe_calls = []

        def vibe_transport(tool, args):
            vibe_calls.append(tool)
            if tool == "list_tasks":
                return {
                    "items": [
                        {
                            "key": "DEMO-1",
                            "version": 1,
                            "title": "Old bug",
                            "description": "Desc",
                            "columnName": "TO DO",
                            "createdAt": "2026-11-01T10:00:00Z",
                        }
                    ]
                }
            if tool == "get_task":
                return {
                    "items": [
                        {
                            "key": "DEMO-1",
                            "version": 1,
                            "title": "Old bug",
                            "description": "Desc",
                            "columnName": "TO DO",
                            "createdAt": "2026-11-01T10:00:00Z",
                        }
                    ]
                }
            if tool == "list_task_comments":
                return {"items": [{"content": "Already resolved in commit abc123"}]}
            if tool == "update_task":
                return {"task": {"key": "DEMO-1", "version": 2}}
            return {}

        vibe = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"), transport=vibe_transport)
        pending = vibe.list_pending()
        self.assertEqual(pending[0].created_at, "2026-11-01T10:00:00Z")
        self.assertEqual(pending[0].comments, ())
        self.assertEqual(vibe_calls, ["list_tasks"])

        hydrated = vibe.get_task("DEMO-1")
        self.assertEqual(hydrated.comments, ("Already resolved in commit abc123",))
        claimed = vibe.claim(hydrated, idempotency_key="claim-1")
        self.assertEqual(claimed.version, 2)
        self.assertEqual(claimed.title, "Old bug")
        self.assertEqual(claimed.description, "Desc")
        self.assertEqual(claimed.status, "IN PROGRESS")
        self.assertEqual(claimed.comments, ("Already resolved in commit abc123",))

        gh = GitHubIssuesTracker(
            TrackerConfig(board_id="g1", type="github", repo="org/repo", todo="open"),
            http_call=lambda m, path, body: {"number": 5, "title": "T", "body": "B", "created_at": "2026-11-02T00:00:00Z", "labels": []}
            if not path.endswith("/comments?per_page=50")
            else [{"body": "Fixed last week"}],
        )
        gh_task = gh.get_task("GH-5")
        self.assertEqual(gh_task.created_at, "2026-11-02T00:00:00Z")
        self.assertEqual(gh_task.comments, ("Fixed last week",))

        fj = ForgejoIssuesTracker(
            TrackerConfig(board_id="f1", type="forgejo", endpoint="https://git.example.com", repo="org/repo"),
            http_call=lambda m, path, body: {"number": 6, "title": "T", "body": "B", "created_at": "2026-11-03T00:00:00Z", "labels": []}
            if not path.endswith("/comments?limit=50")
            else [{"body": "Superseded"}],
        )
        fj_task = fj.get_task("FJ-6")
        self.assertEqual(fj_task.created_at, "2026-11-03T00:00:00Z")
        self.assertEqual(fj_task.comments, ("Superseded",))

    def test_vibe_active_sprint_routing_and_backlog_fallback(self):
        calls = []
        fail_active_create = [False]

        def transport(tool, args):
            calls.append((tool, args))
            if tool == "list_sprints":
                return {
                    "items": [
                        {
                            "id": "sp-1",
                            "name": "Sprint 1",
                            "status": "active",
                            "startDay": "2026-12-28",
                            "endDay": "2027-01-03",
                            "taskCounts": {"total": 3, "todo": 2, "inProgress": 1, "done": 0},
                        }
                    ]
                }
            if tool == "list_tasks":
                if args.get("sprintId") == "active":
                    return {"items": [{"key": "DEMO-2", "version": 1, "title": "In sprint", "columnName": "TO DO", "sprintId": "sp-1"}]}
                return {
                    "items": [
                        {"key": "DEMO-1", "version": 1, "title": "Backlog", "columnName": "TO DO"},
                        {"key": "DEMO-2", "version": 1, "title": "In sprint", "columnName": "TO DO", "sprintId": "sp-1"},
                    ]
                }
            if tool == "create_task":
                if fail_active_create[0] and args.get("sprintId") == "active":
                    raise TrackerError("no active sprint")
                return {"task": {"key": "DEMO-99", "version": 1, "title": args["title"], "columnName": "TO DO", "sprintId": args.get("sprintId", "")}}
            if tool == "update_task":
                return {"task": {"key": args["taskKey"], "version": args["expectedVersion"] + 1, "title": "Moved", "columnName": "TO DO", "sprintId": "sp-1"}}
            return {}

        vibe = VibeTracker(
            TrackerConfig(board_id="v1", type="vibe", project="DEMO", team="Auto"),
            transport=transport,
            use_active_sprint=True,
        )
        sp = vibe.get_active_sprint()
        self.assertIsNotNone(sp)
        assert sp is not None
        self.assertEqual(sp.name, "Sprint 1")

        pending = vibe.list_pending()
        self.assertEqual([t.key for t in pending], ["DEMO-2", "DEMO-1"])

        created = vibe.create_task(title="Urgent bug", description="Details")
        self.assertEqual(created.sprint_id, "active")

        # When no active sprint exists, create_task falls back cleanly to backlog
        fail_active_create[0] = True
        fallback = vibe.create_task(title="Fallback bug", description="Details")
        self.assertEqual(fallback.sprint_id, "")

        moved = vibe.move_to_active_sprint(pending[1], idempotency_key="idem-move-1")
        self.assertEqual(moved.sprint_id, "sp-1")

    def test_vibe_and_inmemory_update_task_description_and_conflict(self):
        from autofixer.trackers.base import ConflictError

        seen_calls: list[tuple[str, dict]] = []

        def transport(tool, args):
            seen_calls.append((tool, dict(args)))
            if tool == "update_task":
                if args.get("expectedVersion") != 1:
                    raise ConflictError("stale version")
                return {
                    "task": {
                        "key": args["taskKey"],
                        "version": 2,
                        "title": "Demo",
                        "description": args.get("description", ""),
                        "columnName": args.get("column", "TO DO"),
                    }
                }
            return {}

        vibe = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"), transport=transport)
        t = Task(board_id="v1", key="DEMO-7", version=1, title="Demo", description="Old", status="IN PROGRESS")
        upd = vibe.update_task(t, description="New details", column="TO DO", idempotency_key="upd-1")
        self.assertEqual(upd.version, 2)
        self.assertEqual(upd.description, "New details")
        self.assertEqual(upd.status, "TO DO")
        self.assertEqual(seen_calls[-1][1]["contentFormat"], "markdown")

        # InMemoryTracker optimistic locking + idempotency
        mem = InMemoryTracker(TrackerConfig(board_id="m1", type="vibe", project="MEM"), optimistic_locking=True)
        mem.seed(Task(board_id="m1", key="MEM-1", version=1, title="One", description="Initial", status="IN PROGRESS"))
        u1 = mem.update_task(mem.get_task("MEM-1"), description="Updated", column="TO DO", idempotency_key="m-upd-1")
        u2 = mem.update_task(Task(board_id="m1", key="MEM-1", version=1, title="One", description="Initial", status="IN PROGRESS"), description="Updated", column="TO DO", idempotency_key="m-upd-1")
        self.assertEqual(u1.version, 2)
        self.assertEqual(u2.version, 2)
        self.assertEqual(mem.get_task("MEM-1").description, "Updated")
        with self.assertRaises(ConflictError):
            mem.update_task(Task(board_id="m1", key="MEM-1", version=1, title="One", description="x", status="TO DO"), description="Stale", idempotency_key="m-upd-2")

    def test_vibe_get_tasks_batch_chunks_without_comments_and_no_401_retry(self):
        calls: list[tuple[str, dict]] = []

        def transport(tool, args):
            calls.append((tool, dict(args)))
            if tool == "get_task":
                return {
                    "items": [
                        {"key": k, "version": 2, "title": f"Title {k}", "columnName": "DONE"}
                        for k in args.get("keys", [])
                    ]
                }
            raise AssertionError(f"unexpected tool call: {tool}")

        vibe = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"), transport=transport)
        keys = [f"DEMO-{i}" for i in range(1, 61)] + ["DEMO-1", ""]
        result = vibe.get_tasks_batch(keys)
        self.assertEqual(len(result), 60)
        self.assertEqual(result["DEMO-60"].status, "DONE")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(calls[0][1]["keys"]), 50)
        self.assertEqual(len(calls[1][1]["keys"]), 10)
        self.assertFalse(any(t == "list_task_comments" for t, _ in calls))

        # HTTP 401/429 must raise immediately without triggering a retry call.
        rpc_calls = [0]

        def fail_401(method, params, *, notification=False):
            if method == "tools/call":
                rpc_calls[0] += 1
                raise TrackerError("vibe HTTP 401")
            return {}

        vibe_http = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"))
        vibe_http._initialized = True
        vibe_http._rpc = fail_401  # type: ignore[method-assign]
        with self.assertRaises(TrackerError):
            vibe_http._call("get_task", {"keys": ["DEMO-1"]})
        self.assertEqual(rpc_calls[0], 1)

    def test_tracker_outbox_queues_on_outage_and_replays_on_recovery(self):
        import tempfile
        from pathlib import Path
        from autofixer.observability.journal import EventJournal
        from autofixer.observability.store import StateStore
        from autofixer.trackers.base import TrackerAdapter
        from autofixer.trackers.outbox import flush_tracker_outbox, safe_post_comment, safe_transition

        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td) / "state.db")
            journal = EventJournal(store, component="worker")
            mem = InMemoryTracker(TrackerConfig(board_id="b1", type="vibe", project="DEMO"))
            mem.seed(Task(board_id="b1", key="DEMO-1", version=1, title="Task 1", description="Fix", status="IN PROGRESS"))

            outage = [True]

            class FlakyTracker(TrackerAdapter):
                def __init__(self, inner: InMemoryTracker):
                    super().__init__(inner.config)
                    self.inner = inner
                    self.calls: list[str] = []

                def list_pending(self):
                    return self.inner.list_pending()

                def get_task(self, key: str):
                    self.calls.append(f"get:{key}")
                    if outage[0]:
                        raise TrackerError("vibe HTTP 401")
                    return self.inner.get_task(key)

                def claim(self, task, *, idempotency_key: str):
                    return self.inner.claim(task, idempotency_key=idempotency_key)

                def post_comment(self, key: str, content: str, *, idempotency_key: str):
                    self.calls.append(f"comment:{key}")
                    if outage[0]:
                        raise TrackerError("vibe HTTP 401")
                    self.inner.post_comment(key, content, idempotency_key=idempotency_key)

                def transition(self, task, target_column: str, *, idempotency_key: str):
                    self.calls.append(f"transition:{task.key}->{target_column}")
                    if outage[0]:
                        raise TrackerError("vibe HTTP 401")
                    return self.inner.transition(task, target_column, idempotency_key=idempotency_key)

                def create_task(self, **kwargs):
                    return self.inner.create_task(**kwargs)

            flaky = FlakyTracker(mem)
            ok_c = safe_post_comment(
                store,
                flaky,
                project_id="proj-a",
                board_id="b1",
                task_key="DEMO-1",
                body="Fix ready (Bearer secret-token-123)",
                idempotency_key="idem-c1",
            )
            ok_t = safe_transition(
                store,
                flaky,
                project_id="proj-a",
                board_id="b1",
                task=None,
                task_key="DEMO-1",
                target_column="CODE REVIEW",
                idempotency_key="idem-t1",
            )
            # Duplicate idempotency_key must not create a second queued op
            safe_post_comment(
                store,
                flaky,
                project_id="proj-a",
                board_id="b1",
                task_key="DEMO-1",
                body="Fix ready (Bearer secret-token-123)",
                idempotency_key="idem-c1",
            )
            self.assertFalse(ok_c)
            self.assertFalse(ok_t)
            queued = store.list_pending_tracker_ops(status="pending")
            self.assertEqual(len(queued), 2)
            self.assertNotIn("secret-token-123", str(queued[0]["payload"]))

            # While board is still failing, flush fails fast after 1 attempt per board
            flaky.calls.clear()
            res_down = flush_tracker_outbox(store, {"b1": flaky}, journal=journal)
            self.assertEqual(res_down["delivered"], 0)
            self.assertEqual(res_down["failed"], 1)
            self.assertEqual(len(flaky.calls), 1)

            # Once board recovers, both comment and fresh-version transition replay cleanly
            outage[0] = False
            flaky.calls.clear()
            res_up = flush_tracker_outbox(store, {"b1": flaky}, healthy_boards={"b1"}, journal=journal)
            self.assertEqual(res_up["delivered"], 2)
            self.assertEqual(res_up["failed"], 0)
            self.assertEqual(store.list_pending_tracker_ops(status="pending"), [])
            self.assertEqual(mem.get_task("DEMO-1").status, "CODE REVIEW")
            self.assertEqual(len(mem.comments_for("DEMO-1")), 1)
            events = store.list_events(project_id="proj-a", limit=10)
            self.assertTrue(any(e["stage"] == "tracker_outbox" and e["state"] == "confirmed" for e in events))

    def test_github_and_forgejo_closed_state_and_done_transitions_and_vibe_list_sprints(self):
        gh_reqs: list[tuple[str, str, dict | None]] = []

        def gh_http(method, path, body):
            gh_reqs.append((method, path, body))
            if method == "GET" and path.endswith("/issues/5"):
                return {
                    "number": 5,
                    "state": "closed",
                    "title": "Closed issue",
                    "body": "desc",
                    "labels": [{"name": "autofix"}, {"name": "needs-rework"}],
                    "html_url": "https://github.com/o/r/issues/5",
                }
            if method == "GET" and "/comments" in path:
                return []
            if method == "PATCH":
                return {
                    "number": 5,
                    "state": body.get("state", "open") if body else "open",
                    "title": "Closed issue",
                    "body": "desc",
                    "labels": [{"name": lbl} for lbl in (body.get("labels", []) if body else [])],
                    "html_url": "https://github.com/o/r/issues/5",
                }
            return {}

        gh = GitHubIssuesTracker(
            TrackerConfig(
                board_id="gh",
                type="github",
                repo="o/r",
                todo="autofix",
                progress="in-progress",
                review="in-review",
                rework="needs-rework",
                done="closed",
            ),
            http_call=gh_http,
        )
        t_closed = gh.get_task("GH-5")
        self.assertEqual(t_closed.status, "closed")

        open_task = Task(
            board_id="gh",
            key="GH-5",
            version=1,
            title="Open",
            description="d",
            status="in-progress",
            labels=("autofix", "in-progress", "bug"),
        )
        closed_after = gh.transition(open_task, "closed", idempotency_key="gh-close-1")
        self.assertEqual(closed_after.status, "closed")
        patch_call = next(b for m, _, b in gh_reqs if m == "PATCH")
        self.assertEqual(patch_call["state"], "closed")
        self.assertEqual(patch_call["labels"], ["bug"])

        fj_reqs: list[tuple[str, str, dict | None]] = []

        def fj_http(method, path, body):
            fj_reqs.append((method, path, body))
            if method == "GET" and path.endswith("/issues/9"):
                return {
                    "number": 9,
                    "state": "closed",
                    "title": "FJ closed",
                    "body": "",
                    "labels": [{"name": "in-progress"}],
                    "html_url": "https://git.example/o/r/issues/9",
                }
            if method == "GET" and "/comments" in path:
                return []
            return {}

        fj = ForgejoIssuesTracker(
            TrackerConfig(board_id="fj", type="forgejo", endpoint="https://git.example", repo="o/r", done="closed"),
            http_call=fj_http,
        )
        self.assertEqual(fj.get_task("FJ-9").status, "closed")
        fj_res = fj.transition(
            Task(board_id="fj", key="FJ-9", version=1, title="t", description="", status="IN PROGRESS"),
            "DONE",
            idempotency_key="fj-close-1",
        )
        self.assertEqual(fj_res.status, "closed")
        self.assertTrue(any(m == "PATCH" and b == {"state": "closed"} for m, _, b in fj_reqs))

        def vibe_transport(tool, args):
            self.assertEqual(tool, "list_sprints")
            self.assertEqual(args["status"], ["active", "closed"])
            return {
                "items": [
                    {"id": "sp-2", "name": "Sprint 2", "status": "active", "startDay": "2027-01-04", "endDay": "2027-01-10"},
                    {"id": "sp-1", "name": "Sprint 1", "status": "closed", "startDay": "2026-12-28", "endDay": "2027-01-03"},
                ]
            }

        vibe = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"), transport=vibe_transport)
        sprints = vibe.list_sprints(statuses=("active", "closed"))
        self.assertEqual([(s.id, s.status) for s in sprints], [("sp-2", "active"), ("sp-1", "closed")])

    def test_vibe_normalizes_invalid_idempotency_keys_and_outbox_does_not_hol_block_on_validation(self):
        import re
        from autofixer.observability.store import StateStore
        from autofixer.trackers.base import TrackerError
        from autofixer.trackers.outbox import flush_tracker_outbox
        from autofixer.trackers.vibe import normalize_vibe_idempotency_key

        pat = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
        # Valid key preserved verbatim
        self.assertEqual(normalize_vibe_idempotency_key("autofixer-DEMO-1-comment"), "autofixer-DEMO-1-comment")
        # Oversized key with '|' and '/' (e.g. PR URL dep_id) is normalized deterministically to Vibe's contract
        bad_key = (
            "supervisor-extpr-comment-b1:DEMO-533:pr:app:941|"
            "https://git.example.com/org/monorepo/pulls/941-non_competing-" + "x" * 60
        )
        norm1 = normalize_vibe_idempotency_key(bad_key)
        norm2 = normalize_vibe_idempotency_key(bad_key)
        self.assertEqual(norm1, norm2)
        self.assertRegex(norm1, pat)
        self.assertRegex(normalize_vibe_idempotency_key("k1"), pat)

        seen_keys: list[str] = []

        def vibe_tx(tool, args):
            seen_keys.append(args["idempotencyKey"])
            if tool == "update_task":
                return {"task": {"key": "DEMO-1", "version": 2, "title": "T", "columnName": "TO DO"}}
            return {"ok": True}

        vibe = VibeTracker(TrackerConfig(board_id="v1", type="vibe", project="DEMO"), transport=vibe_tx)
        vibe.post_comment("DEMO-1", "hi", idempotency_key=bad_key)
        vibe.transition(
            Task(board_id="v1", key="DEMO-1", version=1, title="T", description="", status="IN PROGRESS"),
            "TO DO",
            idempotency_key=bad_key,
        )
        self.assertEqual(len(seen_keys), 2)
        for k in seen_keys:
            self.assertRegex(k, pat)

        # Outbox must not head-of-line block other ops on the same board when one op fails with VALIDATION
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                store.enqueue_tracker_op(
                    project_id="p1",
                    board_id="b1",
                    task_key="DEMO-1",
                    op_kind="post_comment",
                    payload={"body": "bad"},
                    idempotency_key="op-bad",
                )
                store.enqueue_tracker_op(
                    project_id="p1",
                    board_id="b1",
                    task_key="DEMO-2",
                    op_kind="post_comment",
                    payload={"body": "good"},
                    idempotency_key="op-good",
                )
                delivered_keys: list[str] = []

                class _ValidationBoard:
                    def post_comment(self, key, body, *, idempotency_key=""):
                        if key == "DEMO-1":
                            raise TrackerError("vibe tool error: VALIDATION")
                        delivered_keys.append(key)

                res = flush_tracker_outbox(store, {"b1": _ValidationBoard()})  # type: ignore[dict-item]
                self.assertEqual(res["failed"], 1)
                self.assertEqual(res["delivered"], 1)
                self.assertEqual(delivered_keys, ["DEMO-2"])
            finally:
                store.close()

    def test_shared_board_classifier_timeout_does_not_crash_poll_cycle(self):
        from autofixer.cli import _classify_shared_board_candidate
        from autofixer.core.models import ProjectProfile, RepoConfig
        from autofixer.observability.journal import EventJournal
        from autofixer.observability.store import StateStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                journal = EventJournal(store, component="worker")
                p1 = ProjectProfile(
                    id="p1",
                    tracker=TrackerConfig(board_id="b-shared", type="memory"),
                    repos={"app": RepoConfig("app", Path(tmp))},
                )

                class _TimeoutClassifier:
                    def classify(self, task, profiles, *, run_id=""):
                        raise OSError("provider request failed: <urlopen error [Errno 110] Connection timed out>")

                cand = Task(board_id="b-shared", key="SH-1", version=2, title="Unbound task", description="", status="TO DO")
                res = _classify_shared_board_candidate(
                    _TimeoutClassifier(),  # type: ignore[arg-type]
                    cand,
                    [p1],
                    journal=journal,
                    board_id="b-shared",
                )
                self.assertIsNone(res)
                events = store.list_events(limit=5)
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["stage"], "classify")
                self.assertEqual(events[0]["state"], "rejected")
                self.assertEqual(events[0]["task_key"], "SH-1")
                self.assertIn("Connection timed out", str(events[0]["details"]))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
