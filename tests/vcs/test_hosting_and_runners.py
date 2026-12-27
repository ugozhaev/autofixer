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
        self.assertTrue(gh_calls[0][2]["draft"])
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

        from autofixer.core.summary import build_published_summary
        from autofixer.vcs.workspace import resolve_base_ref

        self.assertEqual(resolve_base_ref("origin/master"), "refs/remotes/origin/master")
        self.assertEqual(resolve_base_ref("master"), "refs/heads/master")
        summary = build_published_summary(
            task_title="Fix bug",
            branch="repair/x-v1",
            repo_count=2,
            file_count=3,
            pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/4", "api": "https://git.example.com/org/api/pulls/3"},
        )
        self.assertIn("- api: https://git.example.com/org/api/pulls/3", summary)
        self.assertIn("- web: https://bitbucket.org/org/web/pull-requests/4", summary)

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
