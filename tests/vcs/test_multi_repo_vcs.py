from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import FileEdit, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.core.receipts import ReceiptStore
from autofixer.vcs.patch import apply_edits
from autofixer.vcs.publish import publish_multi_repo, resume_publication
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


if __name__ == "__main__":
    unittest.main()
