from pathlib import Path
import unittest

from autofixer.core.models import DeliveryPolicy, RepoConfig
from autofixer.core.summary import build_published_summary, format_run_summary
from autofixer.vcs.hosting.base import is_competing_pr_branches, parse_pr_number
from autofixer.vcs.hosting.bitbucket import BitbucketHostingProvider
from autofixer.vcs.hosting.forgejo import ForgejoHostingProvider
from autofixer.vcs.hosting.github import GitHubHostingProvider
from autofixer.vcs.workspace import resolve_base_ref


class TestHostingAndSummary(unittest.TestCase):
    def test_pr_providers_open_status_merge_and_summary(self):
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
            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
        )
        bb = BitbucketHostingProvider(
            http_call=lambda m, p, b: (bb_calls.append((m, p, b)) or {"links": {"html": {"href": "https://bitbucket.org/org/web/pull-requests/4"}}})
        )
        self.assertIn("/pull-requests/4", bb.open_draft_pr(repo_cfg=bb_repo, branch="repair/x-v1", title="Fix", body="B"))
        self.assertEqual(bb_calls[0][2]["title"], "Fix")
        self.assertEqual(bb_calls[0][2]["destination"]["branch"]["name"], "master")

        self.assertEqual(resolve_base_ref("origin/master"), "refs/remotes/origin/master")
        self.assertEqual(resolve_base_ref("master"), "refs/heads/master")
        self.assertTrue(is_competing_pr_branches("feature/x", "master", bb_repo))
        self.assertFalse(is_competing_pr_branches("master", "release", bb_repo))

        summary = build_published_summary(
            task_title="Fix bug",
            cause="Null pointer in handler",
            branch="repair/x-v1",
            repo_count=2,
            file_count=3,
            pr_urls={"web": "https://bitbucket.org/org/web/pull-requests/4", "api": "https://git.example.com/org/api/pulls/3"},
        )
        self.assertIn("- api: https://git.example.com/org/api/pulls/3", summary)
        self.assertIn("- web: https://bitbucket.org/org/web/pull-requests/4", summary)
        self.assertEqual(format_run_summary({"status": "published", "summary": summary, "branch": "repair/x-v1"}), summary)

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

        # close_pr on Bitbucket, GitHub, and Forgejo (skips already merged/declined cleanly)
        bb_close_calls = []
        bb_c = BitbucketHostingProvider(
            http_call=lambda m, p, b: (
                bb_close_calls.append((m, p, b))
                or ({"state": "OPEN", "draft": False, "title": "Old"} if m == "GET" else {"state": "DECLINED"})
            )
        )
        cres_bb = bb_c.close_pr(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/4455", reason="superseded")
        self.assertTrue(cres_bb["closed"])
        self.assertEqual(bb_close_calls[-1][0], "POST")
        self.assertTrue(bb_close_calls[-1][1].endswith("/pullrequests/4455/decline"))

        bb_merged_c = BitbucketHostingProvider(
            http_call=lambda m, p, b: {"state": "MERGED", "draft": False, "title": "Done"} if m == "GET" else (_ for _ in ()).throw(AssertionError("must not decline merged PR"))
        )
        cres_merged = bb_merged_c.close_pr(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/4482")
        self.assertFalse(cres_merged["closed"])
        self.assertTrue(cres_merged["already_closed"])

        gh_close_calls = []
        gh_c = GitHubHostingProvider(
            http_call=lambda m, p, b: (
                gh_close_calls.append((m, p, b))
                or ({"state": "open", "merged": False, "draft": False, "title": "Old"} if m == "GET" else {"state": "closed"})
            )
        )
        self.assertTrue(gh_c.close_pr(repo_cfg=repo_cfg, pr_url="https://github.com/org/api/pull/9")["closed"])
        self.assertEqual(gh_close_calls[-1][0], "PATCH")
        self.assertEqual(gh_close_calls[-1][2], {"state": "closed"})

        fj_close_calls = []
        fj_c = ForgejoHostingProvider(
            http_call=lambda m, p, b: (
                fj_close_calls.append((m, p, b))
                or ({"state": "open", "merged": False, "draft": False, "title": "Old"} if m == "GET" else {"state": "closed"})
            )
        )
        self.assertTrue(fj_c.close_pr(repo_cfg=repo_cfg, pr_url="https://git.example.com/org/api/pulls/8")["closed"])
        self.assertEqual(fj_close_calls[-1][0], "PATCH")
        self.assertEqual(fj_close_calls[-1][2], {"state": "closed"})

    def test_hosting_retries_transient_errors_and_idempotent_open_draft_pr(self):
        from io import BytesIO
        from unittest.mock import patch
        import urllib.error
        from autofixer.vcs.hosting.base import push_branch_for_pr

        bb_repo = RepoConfig(
            alias="web",
            path=Path("/tmp/web"),
            base="origin/master",
            delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/web", target_branch="master"),
        )
        # 1) Bitbucket _request retries transient URLError and succeeds
        attempts = {"n": 0}

        def flaky_merge(method, path, body):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise urllib.error.URLError("timed out")
            return {"state": "MERGED", "merge_commit": {"hash": "deadbeef"}}

        bb = BitbucketHostingProvider(http_call=flaky_merge, retry_delays=(0.0, 0.0))
        mres = bb.merge_pr(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/10")
        self.assertEqual(mres["state"], "merged")
        self.assertEqual(attempts["n"], 3)

        # 2) Bitbucket _request does NOT retry HTTP 400 validation error
        bad_attempts = {"n": 0}

        def bad_req(method, path, body):
            bad_attempts["n"] += 1
            raise urllib.error.HTTPError("https://api.bitbucket.org", 400, "Bad Request", {}, BytesIO(b"{}"))  # type: ignore[arg-type]

        bb_bad = BitbucketHostingProvider(http_call=bad_req, retry_delays=(0.0, 0.0))
        with self.assertRaises(urllib.error.HTTPError):
            bb_bad.merge_pr(repo_cfg=bb_repo, pr_url="https://bitbucket.org/org/web/pull-requests/10")
        self.assertEqual(bad_attempts["n"], 1)

        # 3) Idempotent open_draft_pr: if POST fails after PR already exists, lookup returns existing URL
        def bb_dup_handler(method, path, body):
            if method == "POST":
                raise urllib.error.HTTPError("https://api.bitbucket.org", 400, "Bad Request", {}, BytesIO(b'{"error":{"message":"already exists"}}'))  # type: ignore[arg-type]
            return {
                "values": [
                    {
                        "source": {"branch": {"name": "repair/thp-767-v7"}},
                        "destination": {"branch": {"name": "master"}},
                        "links": {"html": {"href": "https://bitbucket.org/org/web/pull-requests/4487"}},
                    }
                ]
            }

        bb_dup = BitbucketHostingProvider(http_call=bb_dup_handler, retry_delays=(0.0, 0.0))
        existing_url = bb_dup.open_draft_pr(repo_cfg=bb_repo, branch="repair/thp-767-v7", title="Fix", body="Body")
        self.assertEqual(existing_url, "https://bitbucket.org/org/web/pull-requests/4487")

        # 4) Forgejo & GitHub idempotent open_draft_pr reuse existing PR on 409/422
        fj_repo = RepoConfig(
            alias="mcp",
            path=Path("/tmp/mcp"),
            base="origin/main",
            delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", endpoint="https://git.example", repo="org/mcp", target_branch="main"),
        )

        def fj_dup_handler(method, path, body):
            if method == "POST":
                raise urllib.error.HTTPError("https://git.example", 409, "Conflict", {}, BytesIO(b"{}"))  # type: ignore[arg-type]
            return [
                {
                    "head": {"ref": "repair/x-v1"},
                    "base": {"ref": "main"},
                    "html_url": "https://git.example/org/mcp/pulls/55",
                }
            ]

        fj_dup = ForgejoHostingProvider(http_call=fj_dup_handler, retry_delays=(0.0, 0.0))
        self.assertEqual(
            fj_dup.open_draft_pr(repo_cfg=fj_repo, branch="repair/x-v1", title="Fix", body="Body"),
            "https://git.example/org/mcp/pulls/55",
        )

        gh_repo = RepoConfig(
            alias="api",
            path=Path("/tmp/api"),
            base="main",
            delivery=DeliveryPolicy(mode="draft_pr", provider="github", repo="org/api"),
        )

        def gh_dup_handler(method, path, body):
            if method == "POST":
                raise urllib.error.HTTPError("https://api.github.com", 422, "Unprocessable", {}, BytesIO(b"{}"))  # type: ignore[arg-type]
            return [
                {
                    "head": {"ref": "repair/x-v1"},
                    "base": {"ref": "main"},
                    "html_url": "https://github.com/org/api/pull/77",
                }
            ]

        gh_dup = GitHubHostingProvider(http_call=gh_dup_handler, retry_delays=(0.0, 0.0))
        self.assertEqual(
            gh_dup.open_draft_pr(repo_cfg=gh_repo, branch="repair/x-v1", title="Fix", body="Body"),
            "https://github.com/org/api/pull/77",
        )

        # 5) push_branch_for_pr retries transient git transport timeout
        push_calls = {"n": 0}

        def fake_git_run(*args, **kwargs):
            push_calls["n"] += 1
            if push_calls["n"] < 2:
                raise subprocess.TimeoutExpired(["git", "push"], 60)
            return b""

        import subprocess

        with patch("autofixer.vcs.hosting.base.git_run", side_effect=fake_git_run):
            push_branch_for_pr(bb_repo, "repair/x-v1", retry_delays=(0.0, 0.0))
        self.assertEqual(push_calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
