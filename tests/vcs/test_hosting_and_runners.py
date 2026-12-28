from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import DeliveryPolicy, PatchSet, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.runners.plugin_runner import ExternalPluginRunner
from autofixer.runners.remote_runner import RemoteRunner
from autofixer.vcs.hosting.bitbucket import BitbucketHostingProvider
from autofixer.vcs.hosting.forgejo import ForgejoHostingProvider
from autofixer.vcs.hosting.github import GitHubHostingProvider


class TestHostingAndRunners(unittest.TestCase):
    def test_draft_pr_providers_cross_link_and_never_auto_merge(self):
        gh_calls = []
        gh = GitHubHostingProvider(
            http_call=lambda m, p, b: (gh_calls.append((m, p, b)) or {"html_url": "https://github.com/org/api/pull/1"})
            if m == "POST"
            else [{"body": "Please fix edge case, token=abc123"}]
        )
        repo_cfg = RepoConfig(
            alias="api",
            path=Path("/tmp/api"),
            base="main",
            edit_paths=("src/**",),
            delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/api"),
        )
        url = gh.open_draft_pr(
            repo_cfg=repo_cfg,
            branch="repair/demo-1-v1",
            title="[DEMO-1] Fix",
            body="Summary",
            sibling_prs={"web": "https://github.com/org/web/pull/2"},
            merge_order=("api", "web"),
        )
        self.assertEqual(url, "https://github.com/org/api/pull/1")
        self.assertFalse(gh_calls[0][2]["draft"])
        self.assertIn("https://github.com/org/web/pull/2", gh_calls[0][2]["body"])
        comments = gh.list_review_comments(repo_cfg=repo_cfg, pr_number=1)
        self.assertNotIn("abc123", comments[0])

        fj_calls = []
        fj = ForgejoHostingProvider(
            http_call=lambda m, p, b: (fj_calls.append((m, p, b)) or {"html_url": "https://git.example.com/org/api/pulls/3"})
        )
        self.assertIn("/pulls/3", fj.open_draft_pr(repo_cfg=repo_cfg, branch="repair/x-v1", title="Fix", body="B"))
        self.assertEqual(fj_calls[0][2]["base"], "main")

        bb_calls = []
        bb_repo = RepoConfig(
            alias="web",
            path=Path("/tmp/web"),
            base="origin/master",
            edit_paths=("src/**",),
            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
        )
        bb = BitbucketHostingProvider(
            http_call=lambda m, p, b: (bb_calls.append((m, p, b)) or {"links": {"html": {"href": "https://bitbucket.org/org/web/pull-requests/4"}}})
        )
        self.assertIn("/pull-requests/4", bb.open_draft_pr(repo_cfg=bb_repo, branch="repair/x-v1", title="Fix", body="B"))
        self.assertEqual(bb_calls[0][2]["destination"]["branch"]["name"], "master")

        from autofixer.core.summary import build_published_summary, condense_human_text, format_run_summary
        from autofixer.vcs.workspace import resolve_base_ref

        self.assertEqual(resolve_base_ref("origin/master"), "refs/remotes/origin/master")
        self.assertEqual(resolve_base_ref("master"), "refs/heads/master")
        long_cause = "Очень подробное описание причины проблемы " * 25 + "КОНЕЦ_ПРИЧИНЫ."
        summary = build_published_summary(
            task_title="Fix bug",
            cause=long_cause,
            branch="repair/x-v1",
            repo_count=2,
            file_count=3,
            pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/4", "api": "https://git.example.com/org/api/pulls/3"},
        )
        self.assertIn("КОНЕЦ_ПРИЧИНЫ.", summary)
        self.assertIn("- api: https://git.example.com/org/api/pulls/3", summary)
        self.assertIn("- web: https://bitbucket.org/org/web/pull-requests/4", summary)
        rendered = format_run_summary({"status": "published", "summary": summary, "branch": "repair/x-v1"})
        self.assertEqual(rendered, summary)
        self.assertIn("https://bitbucket.org/org/web/pull-requests/4", rendered)

        # condense_human_text uses triage model for verbose text and falls back to full cleaned text without cutting
        class _FakeCondenseRouter:
            def __init__(self, fail: bool = False):
                self.fail = fail

            def invoke_triage(self, *, parse, **_kw):
                if self.fail:
                    raise OSError("network down")
                from autofixer.llm.providers import ProviderResult

                ok, val = parse(ProviderResult(reply={"text": "Краткая понятная суть."}, metadata={}, input_tokens=20, output_tokens=5), 0.001)
                assert ok
                return val

        class _DummyProfile:
            id = "p"
            models = None
            budgets = None
            autonomy = type("A", (), {"report_language": "ru"})()

        short_out, tok_c, cost_c = condense_human_text(long_cause, router=_FakeCondenseRouter(), profile=_DummyProfile(), run_id="r1")
        self.assertEqual(short_out, "Краткая понятная суть.")
        self.assertEqual(tok_c, 25)
        self.assertAlmostEqual(cost_c, 0.001)
        fallback_out, tok_f, _ = condense_human_text(long_cause, router=_FakeCondenseRouter(fail=True), profile=_DummyProfile(), run_id="r1")
        self.assertIn("КОНЕЦ_ПРИЧИНЫ.", fallback_out)
        self.assertEqual(tok_f, 0)

        from autofixer.vcs.hosting.base import parse_pr_number

        self.assertEqual(parse_pr_number("https://bitbucket.org/org/web/pull-requests/4406"), 4406)
        self.assertEqual(parse_pr_number("https://git.example.com/org/api/pulls/42"), 42)
        self.assertEqual(parse_pr_number("https://github.com/org/api/pull/7"), 7)

        bb_merge_calls = []
        bb_m = BitbucketHostingProvider(
            http_call=lambda m, p, b: (
                bb_merge_calls.append((m, p, b))
                or ({"state": "OPEN", "draft": False, "title": "Fix"} if m == "GET" else {"state": "MERGED", "merge_commit": {"hash": "abc"}})
            )
        )
        st = bb_m.get_pr_status(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/4406")
        self.assertTrue(st.mergeable)
        self.assertFalse(st.merged)
        mres = bb_m.merge_pr(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/4406")
        self.assertEqual(mres["state"], "merged")
        self.assertEqual(bb_merge_calls[-1][0], "POST")
        self.assertIn("/pullrequests/4406/merge", bb_merge_calls[-1][1])

        fj_merge_calls = []
        fj_m = ForgejoHostingProvider(
            http_call=lambda m, p, b: (
                fj_merge_calls.append((m, p, b))
                or ({"state": "open", "merged": False, "mergeable": True, "draft": False, "title": "Fix"} if m == "GET" else {})
            )
        )
        self.assertTrue(fj_m.get_pr_status(repo_cfg=repo_cfg, pr_url="https://git.example.com/org/api/pulls/42").mergeable)
        fj_m.merge_pr(repo_cfg=repo_cfg, pr_url="https://git.example.com/org/api/pulls/42")
        self.assertEqual(fj_merge_calls[-1][0], "POST")
        self.assertIn("/pulls/42/merge", fj_merge_calls[-1][1])

    def test_open_pr_discovery_changed_files_overlap_and_fail_open(self):
        from autofixer.vcs.hosting.base import collect_open_prs, find_open_pr_file_overlaps

        bb_repo = RepoConfig(
            alias="backend",
            path=Path("/tmp/backend"),
            base="origin/master",
            edit_paths=("src/**",),
            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/backend", target_branch="master"),
        )
        fj_repo = RepoConfig(
            alias="mcp",
            path=Path("/tmp/mcp"),
            base="origin/main",
            edit_paths=("src/**",),
            delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", endpoint="https://git.example.com", repo="org/mcp", target_branch="main"),
        )
        gh_repo = RepoConfig(
            alias="web",
            path=Path("/tmp/web"),
            base="origin/main",
            edit_paths=("src/**",),
            delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/web", target_branch="main"),
        )

        def bb_http(method, path, body):
            if "/diffstat" in path:
                return {"values": [{"new": {"path": "src/filter.php"}}, {"old": {"path": "src/old.php"}}]}
            return {
                "values": [
                    {
                        "id": 101,
                        "title": "Fix filter token=secret123",
                        "description": "Solves filter pagination",
                        "updated_on": "2026-12-27T20:46:00Z",
                        "source": {"branch": {"name": "fix/filter-pagination"}},
                        "destination": {"branch": {"name": "master"}},
                        "author": {"display_name": "Dev One"},
                        "links": {"html": {"href": "https://bitbucket.org/org/backend/pull-requests/101"}},
                    },
                    {
                        "id": 102,
                        "title": "[DRAFT] [PROJ-50] Own repair",
                        "description": "",
                        "updated_on": "2026-12-27T21:00:00Z",
                        "source": {"branch": {"name": "repair/proj-50-v1"}},
                        "destination": {"branch": {"name": "master"}},
                        "author": {"display_name": "Bot"},
                        "links": {"html": {"href": "https://bitbucket.org/org/backend/pull-requests/102"}},
                    },
                ]
            }

        def fj_http(method, path, body):
            if "/files" in path:
                return [{"filename": "src/tool.ts"}]
            return [
                {
                    "number": 12,
                    "title": "MCP tool fix",
                    "body": "Body",
                    "updated_at": "2026-12-27T19:00:00Z",
                    "head": {"ref": "feat/mcp-fix"},
                    "base": {"ref": "main"},
                    "user": {"login": "alice"},
                    "html_url": "https://git.example.com/org/mcp/pulls/12",
                }
            ]

        def gh_http(method, path, body):
            raise OSError("github unreachable")

        providers = {
            "bitbucket": BitbucketHostingProvider(http_call=bb_http),
            "forgejo": ForgejoHostingProvider(http_call=fj_http),
            "github": GitHubHostingProvider(http_call=gh_http),
        }
        profile = ProjectProfile(
            id="demo",
            tracker=TrackerConfig(board_id="b1", type="memory"),
            repos={"backend": bb_repo, "mcp": fj_repo, "web": gh_repo},
        )
        prs = collect_open_prs(profile, lambda name: providers[name], exclude_task_key="PROJ-50")
        # Own repair/proj-50-* excluded; GitHub outage failed open; Bitbucket secret redacted
        self.assertEqual([(p.repo_alias, p.number) for p in prs], [("backend", 101), ("mcp", 12)])
        self.assertNotIn("secret123", prs[0].title)

        overlaps = find_open_pr_file_overlaps(
            profile,
            prs,
            {"backend": ["src/filter.php", "src/other.php"]},
            lambda name: providers[name],
        )
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0][0].number, 101)
        self.assertEqual(overlaps[0][1], ["src/filter.php"])

        # GitHub adapter list_open_prs & list_pr_files contract when reachable
        gh_ok = GitHubHostingProvider(
            http_call=lambda m, p, b: [{"filename": "src/app.js"}]
            if "/files" in p
            else [
                {
                    "number": 7,
                    "title": "UI fix",
                    "body": "Details",
                    "updated_at": "2026-12-27T18:00:00Z",
                    "head": {"ref": "fix/ui"},
                    "base": {"ref": "main"},
                    "user": {"login": "bob"},
                    "html_url": "https://github.com/org/web/pull/7",
                }
            ]
        )
        gh_prs = gh_ok.list_open_prs(repo_cfg=gh_repo)
        self.assertEqual(len(gh_prs), 1)
        self.assertEqual(gh_prs[0].number, 7)
        self.assertEqual(gh_ok.list_pr_files(repo_cfg=gh_repo, pr_number=7), ["src/app.js"])

    def test_external_plugin_runner_and_remote_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_repo"
            target_repo.mkdir()
            ext_dir = root / "external_plugins"
            ext_dir.mkdir()

            plugin_file = ext_dir / "oracle.py"
            plugin_file.write_text(
                """
def create_runner(profile):
    class Oracle:
        def verify(self, profile, bases, patch):
            return {"passed": True, "summary": "oracle ok", "regression_passed": True}
    return Oracle()
""",
                encoding="utf-8",
            )
            profile = ProjectProfile(
                id="custom",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=target_repo, edit_paths=("src/**",))},
            )
            patch = PatchSet(files_by_repo={"app": {"src/a.py": "x = 1\n"}})
            res = ExternalPluginRunner(plugin_file).verify(profile, {"app": "a" * 40}, patch)
            self.assertTrue(res.passed)
            self.assertEqual(res.summary, "oracle ok")

            # Plugin located inside target repo is rejected
            inside_plugin = target_repo / "evil_oracle.py"
            inside_plugin.write_text(plugin_file.read_text(encoding="utf-8"), encoding="utf-8")
            with self.assertRaises(ValueError):
                ExternalPluginRunner(inside_plugin).verify(profile, {"app": "a" * 40}, patch)

            # Remote runner validates verdict contract
            remote = RemoteRunner(
                "https://runner.example.com",
                http_call=lambda url, payload, headers: {"passed": True, "summary": "remote ok"},
            )
            rres = remote.verify(profile, {"app": "a" * 40}, patch)
            self.assertTrue(rres.passed)

            bad_remote = RemoteRunner("https://runner.example.com", http_call=lambda u, p, h: {"oops": 1})
            with self.assertRaises(ValueError):
                bad_remote.verify(profile, {"app": "a" * 40}, patch)


if __name__ == "__main__":
    unittest.main()
