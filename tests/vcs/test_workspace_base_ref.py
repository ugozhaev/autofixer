from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import DeliveryPolicy, PatchSet, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.vcs.publish import (
    _is_ref_published,
    _resolve_pr_target_ref,
    check_patch_merge_conflicts,
    publish_multi_repo,
)
from autofixer.vcs.workspace import check_repo_clean, git_run, open_multi_repo_workspace, resolve_base_ref


def _init_repo(path: Path, branch: str, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", branch)
    for rel, body in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")
    return git_run(path, "rev-parse", "--verify", "HEAD").decode().strip()


class TestWorkspaceBaseRef(unittest.TestCase):
    def test_resolve_base_ref_without_repo_root_backwards_compatible(self):
        self.assertEqual(resolve_base_ref("origin/master"), "refs/remotes/origin/master")
        self.assertEqual(resolve_base_ref("origin/feature/foo"), "refs/remotes/origin/feature/foo")
        self.assertEqual(resolve_base_ref("master"), "refs/heads/master")
        self.assertEqual(resolve_base_ref("refs/heads/feature/foo"), "refs/heads/feature/foo")
        self.assertEqual(resolve_base_ref("refs/remotes/origin/feature/foo"), "refs/remotes/origin/feature/foo")

    def test_resolve_base_ref_nonexistent_repo_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            self.assertEqual(resolve_base_ref("feature/foo", missing), "refs/heads/feature/foo")
            repo_cfg = RepoConfig(alias="app", path=missing, base="feature/foo", edit_paths=("src/**",))
            with self.assertRaises(ValueError):
                check_repo_clean(repo_cfg)

    def test_local_slash_named_base_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            branch = "hackathon/answer-checker"
            head_sha = _init_repo(repo_dir, branch, {"src/app.py": "value = 1\n"})
            git_run(repo_dir, "branch", "feature/foo")

            self.assertEqual(resolve_base_ref(branch, repo_dir), f"refs/heads/{branch}")
            self.assertEqual(resolve_base_ref("feature/foo", repo_dir), "refs/heads/feature/foo")

            local_repo = RepoConfig(
                alias="app",
                path=repo_dir,
                base=branch,
                edit_paths=("src/**",),
                delivery=DeliveryPolicy(mode="local_only"),
            )
            self.assertEqual(check_repo_clean(local_repo), head_sha)

            local_profile = ProjectProfile(
                id="demo-local",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": local_repo},
            )
            with open_multi_repo_workspace(local_profile, "THP-809", 1) as ws:
                self.assertEqual(ws.bases["app"], head_sha)
                self.assertEqual(ws.read_text("app", "src/app.py"), "value = 1\n")

            self.assertEqual(_resolve_pr_target_ref(local_repo, fetch=True), (f"refs/heads/{branch}", head_sha))

            patch = PatchSet(files_by_repo={"app": {"src/app.py": "value = 2\n"}})
            self.assertEqual(check_patch_merge_conflicts(local_profile, {"app": head_sha}, patch, fetch=True), {})

            pr_repo = RepoConfig(
                alias="app",
                path=repo_dir,
                base=branch,
                edit_paths=("src/**",),
                delivery=DeliveryPolicy(mode="draft_pr"),
            )
            pr_profile = ProjectProfile(
                id="demo-pr",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": pr_repo},
            )
            self.assertEqual(check_patch_merge_conflicts(pr_profile, {"app": head_sha}, patch, fetch=True), {})

            res = publish_multi_repo(local_profile, {"app": head_sha}, patch, "THP-809", 1)
            self.assertTrue(_is_ref_published(local_repo, res.branch, head_sha, res.commits["app"]))

    def test_remote_slash_named_base_branch_before_and_after_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            bare.mkdir()
            git_run(bare, "init", "--bare", "-b", "main")

            seed = root / "seed"
            remote_sha = _init_repo(seed, "feature/foo", {"src/app.py": "value = 1\n"})
            git_run(seed, "remote", "add", "origin", str(bare))
            git_run(seed, "push", "origin", "feature/foo")

            local_dir = root / "local"
            _init_repo(local_dir, "main", {"src/app.py": "value = 0\n"})
            git_run(local_dir, "remote", "add", "origin", str(bare))

            # Before initial fetch: configured remote "origin" resolves to refs/remotes/..., unknown prefix to refs/heads/...
            self.assertEqual(resolve_base_ref("origin/feature/foo", local_dir), "refs/remotes/origin/feature/foo")
            self.assertEqual(resolve_base_ref("feature/foo", local_dir), "refs/heads/feature/foo")

            repo_cfg = RepoConfig(
                alias="app",
                path=local_dir,
                base="origin/feature/foo",
                edit_paths=("src/**",),
                delivery=DeliveryPolicy(mode="draft_pr"),
            )
            profile = ProjectProfile(
                id="demo-remote",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": repo_cfg},
            )
            with open_multi_repo_workspace(profile, "THP-809", 1) as ws:
                self.assertEqual(ws.bases["app"], remote_sha)
                self.assertEqual(ws.read_text("app", "src/app.py"), "value = 1\n")

            self.assertEqual(check_repo_clean(repo_cfg), remote_sha)
            self.assertEqual(
                _resolve_pr_target_ref(repo_cfg, fetch=True),
                ("refs/remotes/origin/feature/foo", remote_sha),
            )

            patch = PatchSet(files_by_repo={"app": {"src/app.py": "value = 2\n"}})
            self.assertEqual(check_patch_merge_conflicts(profile, {"app": remote_sha}, patch, fetch=True), {})

            (seed / "src/app.py").write_text("value = 3\n", encoding="utf-8")
            git_run(seed, "add", "src/app.py")
            git_run(seed, "commit", "-m", "upstream update")
            updated_sha = git_run(seed, "rev-parse", "--verify", "HEAD").decode().strip()
            git_run(seed, "push", "origin", "feature/foo")

            self.assertEqual(
                _resolve_pr_target_ref(repo_cfg, fetch=True, update_remote_tracking=False),
                ("refs/remotes/origin/feature/foo", updated_sha),
            )
            tracked_sha = git_run(local_dir, "rev-parse", "--verify", "refs/remotes/origin/feature/foo").decode().strip()
            self.assertEqual(tracked_sha, remote_sha)

            res = publish_multi_repo(profile, {"app": remote_sha}, patch, "THP-809", 1)
            self.assertTrue(_is_ref_published(repo_cfg, res.branch, remote_sha, res.commits["app"]))

    def test_resolve_base_ref_precedence_remote_over_local_and_local_over_remote_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            bare.mkdir()
            git_run(bare, "init", "--bare", "-b", "main")

            repo_dir = root / "repo"
            sha = _init_repo(repo_dir, "main", {"src/app.py": "value = 1\n"})

            git_run(repo_dir, "branch", "origin/feature/foo")
            git_run(repo_dir, "remote", "add", "origin", str(bare))
            git_run(repo_dir, "update-ref", "refs/remotes/origin/feature/foo", sha)
            self.assertEqual(resolve_base_ref("origin/feature/foo", repo_dir), "refs/remotes/origin/feature/foo")

            git_run(repo_dir, "remote", "add", "feature", str(bare))
            git_run(repo_dir, "branch", "feature/foo")
            self.assertEqual(resolve_base_ref("feature/foo", repo_dir), "refs/heads/feature/foo")
            self.assertEqual(resolve_base_ref("feature/bar", repo_dir), "refs/remotes/feature/bar")


if __name__ == "__main__":
    unittest.main()
