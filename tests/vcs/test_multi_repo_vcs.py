from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import DeliveryPolicy, FileEdit, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.core.receipts import ReceiptStore
from autofixer.vcs.patch import apply_edits
from autofixer.vcs.publish import check_merge_conflicts, check_patch_merge_conflicts, publish_multi_repo, resume_publication
from autofixer.vcs.workspace import git_run, open_multi_repo_workspace


def _init_repo(path: Path, files: dict[str, str], branch: str = "main") -> str:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", branch)
    for rel, content in files.items():
        dest = path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "initial")
    return git_run(path, "rev-parse", "HEAD").decode().strip()


class TestMultiRepoVcs(unittest.TestCase):
    def _make_profile(self, tmp: Path) -> ProjectProfile:
        api = tmp / "api"
        web = tmp / "web"
        _init_repo(api, {"src/handler.py": "def calc(x):\n    return x + 1\n", "tests/test_h.py": "assert True\n"})
        _init_repo(web, {"src/client.ts": "export const VERSION = 1;\n", ".env": "SECRET=nope\n"})
        return ProjectProfile(
            id="shop",
            tracker=TrackerConfig(board_id="b1", type="memory"),
            repos={
                "api": RepoConfig(
                    alias="api",
                    path=api,
                    base="main",
                    read_paths=("src/**",),
                    edit_paths=("src/**/*.py",),
                    forbidden_paths=(".git/**", "tests/**", ".env*"),
                ),
                "web": RepoConfig(
                    alias="web",
                    path=web,
                    base="main",
                    read_paths=("src/**",),
                    edit_paths=("src/**/*.ts",),
                    forbidden_paths=(".git/**", "tests/**", ".env*"),
                ),
            },
        )

    def test_workspace_exports_only_approved_blobs_and_rejects_disallowed_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = self._make_profile(Path(tmp))
            with open_multi_repo_workspace(profile, "SHOP-1", 1) as ws:
                files = ws.files_by_repo()
                self.assertIn("src/handler.py", files["api"])
                self.assertNotIn("tests/test_h.py", files["api"])
                self.assertIn("src/client.ts", files["web"])
                self.assertNotIn(".env", files["web"])

                # Disallowed path in one repo rejects entire patch
                with self.assertRaises(ValueError):
                    apply_edits(
                        profile,
                        files,
                        [
                            FileEdit("api", "src/handler.py", "return x + 1", "return x + 2"),
                            FileEdit("web", ".env", "SECRET=nope", "SECRET=ok"),
                        ],
                    )

                patch = apply_edits(
                    profile,
                    files,
                    [
                        FileEdit("api", "src/handler.py", "return x + 1", "return x + 2"),
                        FileEdit("web", "src/client.ts", "VERSION = 1", "VERSION = 2"),
                    ],
                )
                self.assertEqual(patch.affected_repos, ("api", "web"))
                self.assertIn("a/api/src/handler.py", patch.unified_diff)
                self.assertIn("b/web/src/client.ts", patch.unified_diff)

    def test_workspace_excludes_individual_files_containing_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "legacy"
            _init_repo(
                repo,
                {
                    "src/clean.py": "def ok():\n    return 1\n",
                    "src/leaked.py": "api_key = 'supersecretvalue123'\n",
                },
            )
            profile = ProjectProfile(
                id="legacy",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=repo, read_paths=("src/**",), edit_paths=("src/**/*.py",))},
            )
            with open_multi_repo_workspace(profile, "LEG-1", 1) as ws:
                files = ws.files_by_repo()["app"]
                self.assertIn("src/clean.py", files)
                self.assertNotIn("src/leaked.py", files)

    def test_two_phase_publish_recovers_after_partial_crash_and_quarantines_on_base_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = self._make_profile(root)
            receipt_store = ReceiptStore(root / "state/shop.json")
            with open_multi_repo_workspace(profile, "SHOP-42", 3) as ws:
                patch = apply_edits(
                    profile,
                    ws.files_by_repo(),
                    [
                        FileEdit("api", "src/handler.py", "return x + 1", "return x + 2"),
                        FileEdit("web", "src/client.ts", "VERSION = 1", "VERSION = 2"),
                    ],
                )
                with self.assertRaises(RuntimeError):
                    publish_multi_repo(
                        profile,
                        ws.bases,
                        patch,
                        "SHOP-42",
                        3,
                        receipt_store=receipt_store,
                        fail_after_repo="api",
                    )

            # Verify api ref exists while web ref is not yet published
            api_ref = git_run(profile.repos["api"].path, "for-each-ref", "--format=%(objectname)", "refs/heads/repair/shop-42-v3").decode().strip()
            web_ref = git_run(profile.repos["web"].path, "for-each-ref", "--format=%(objectname)", "refs/heads/repair/shop-42-v3").decode().strip()
            self.assertTrue(api_ref)
            self.assertEqual(web_ref, "")

            # Recovery finishes web cleanly
            resumed = resume_publication(profile, receipt_store, can_publish=lambda: True)
            self.assertIsNotNone(resumed)
            web_ref_after = git_run(profile.repos["web"].path, "for-each-ref", "--format=%(objectname)", "refs/heads/repair/shop-42-v3").decode().strip()
            self.assertEqual(web_ref_after, resumed.commits["web"])

            # Now test base drift quarantine
            receipt_store2 = ReceiptStore(root / "state/shop2.json")
            with open_multi_repo_workspace(profile, "SHOP-99", 1) as ws2:
                patch2 = apply_edits(
                    profile,
                    ws2.files_by_repo(),
                    [FileEdit("api", "src/handler.py", "return x + 1", "return x + 9")],
                )
                with self.assertRaises(RuntimeError):
                    publish_multi_repo(
                        profile,
                        ws2.bases,
                        patch2,
                        "SHOP-99",
                        1,
                        receipt_store=receipt_store2,
                        fail_after_repo="api",
                    )
            # Advance base branch on api to simulate drift
            (profile.repos["api"].path / "README.md").write_text("drift\n", encoding="utf-8")
            git_run(profile.repos["api"].path, "add", "README.md")
            git_run(profile.repos["api"].path, "commit", "-m", "drift")
            self.assertIsNone(resume_publication(profile, receipt_store2, can_publish=lambda: True))
            self.assertTrue(receipt_store2.is_quarantined("SHOP-99"))

    def test_merge_tree_conflict_detection_clean_conflict_and_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "origin.git"
            git_run(root, "init", "--bare", str(remote))
            local = root / "app"
            base_sha = _init_repo(local, {"src/a.py": "VAL = 1\n", "src/b.py": "OTHER = 1\n"}, branch="master")
            git_run(local, "remote", "add", "origin", str(remote))
            git_run(local, "push", "-u", "origin", "master")

            repo_cfg = RepoConfig(
                alias="app",
                path=local,
                base="origin/master",
                read_paths=("src/**",),
                edit_paths=("src/**/*.py",),
                delivery=DeliveryPolicy(mode="draft_pr", provider="bitbucket", repo="org/app", target_branch="master"),
            )
            profile = ProjectProfile(
                id="mc",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": repo_cfg},
            )

            # Publish a clean repair branch modifying src/a.py
            with open_multi_repo_workspace(profile, "MC-1", 1) as ws:
                patch = apply_edits(
                    profile,
                    ws.files_by_repo(),
                    [FileEdit("app", "src/a.py", "VAL = 1", "VAL = 2")],
                )
                self.assertEqual(check_patch_merge_conflicts(profile, ws.bases, patch, fetch=True), {})
                pub = publish_multi_repo(profile, ws.bases, patch, "MC-1", 1)

            # 1) Clean merge before remote advances
            c1 = check_merge_conflicts(repo_cfg, pub.branch, fetch=True)
            self.assertFalse(c1.has_conflicts)
            self.assertFalse(c1.already_merged)

            # 2) Non-overlapping remote commit on src/b.py -> still clean
            other_clone = root / "other"
            git_run(root, "clone", str(remote), str(other_clone))
            (other_clone / "src/b.py").write_text("OTHER = 99\n", encoding="utf-8")
            git_run(other_clone, "add", "src/b.py")
            git_run(other_clone, "commit", "-m", "non-overlapping")
            git_run(other_clone, "push", "origin", "master")
            c2 = check_merge_conflicts(repo_cfg, pub.branch, fetch=True)
            self.assertFalse(c2.has_conflicts)
            self.assertFalse(c2.already_merged)

            # 3) Conflicting remote commit on src/a.py -> detects exact conflicting file without touching local tree
            (other_clone / "src/a.py").write_text("VAL = 999\n", encoding="utf-8")
            git_run(other_clone, "add", "src/a.py")
            git_run(other_clone, "commit", "-m", "conflicting edit")
            git_run(other_clone, "push", "origin", "master")
            c3 = check_merge_conflicts(repo_cfg, pub.branch, fetch=True)
            self.assertTrue(c3.has_conflicts)
            self.assertFalse(c3.already_merged)
            self.assertIn("src/a.py", c3.conflicting_files)
            # Pre-publish patch check also catches the conflict against fresh origin/master
            conflicts = check_patch_merge_conflicts(profile, {"app": base_sha}, patch, fetch=True)
            self.assertEqual(conflicts, {"app": ("src/a.py",)})

            # 4) Once repair branch commit is merged into origin/master -> already_merged=True
            git_run(local, "push", "origin", f"{pub.branch}:refs/heads/merged-test")
            git_run(other_clone, "fetch", "origin", "merged-test")
            git_run(other_clone, "merge", "--no-ff", "-X", "theirs", "FETCH_HEAD", "-m", "merge repair")
            git_run(other_clone, "push", "origin", "master")
            c4 = check_merge_conflicts(repo_cfg, pub.branch, fetch=True)
            self.assertTrue(c4.already_merged)
            self.assertFalse(c4.has_conflicts)


if __name__ == "__main__":
    unittest.main()
