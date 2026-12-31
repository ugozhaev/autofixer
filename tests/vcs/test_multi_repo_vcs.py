from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import DeliveryPolicy, FileEdit, PatchSet, ProjectProfile, RepoConfig, TrackerConfig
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
                    forbidden_paths=(".git/**", "tests/**", ".env*"),
                ),
                "web": RepoConfig(
                    alias="web",
                    path=web,
                    base="main",
                    read_paths=("src/**",),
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

    def test_workspace_excludes_binary_files_and_keeps_benign_token_literals(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "legacy"
            _init_repo(
                repo,
                {
                    "src/clean.py": "def ok():\n    return 1\n",
                    "src/token_helper.py": "api_key = 'supersecretvalue123'\n",
                    "src/binary.py": "bad\x00data\n",
                },
            )
            profile = ProjectProfile(
                id="legacy",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": RepoConfig(alias="app", path=repo, read_paths=("src/**",))},
            )
            with open_multi_repo_workspace(profile, "LEG-1", 1) as ws:
                files = ws.files_by_repo()["app"]
                self.assertIn("src/clean.py", files)
                self.assertIn("src/token_helper.py", files)
                self.assertNotIn("src/binary.py", files)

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

            # Recovery finishes web cleanly and marks receipt published
            resumed = resume_publication(profile, receipt_store, can_publish=lambda: True)
            self.assertIsNotNone(resumed)
            web_ref_after = git_run(profile.repos["web"].path, "for-each-ref", "--format=%(objectname)", "refs/heads/repair/shop-42-v3").decode().strip()
            self.assertEqual(web_ref_after, resumed.commits["web"])
            self.assertEqual(receipt_store.read()["status"], "published")
            self.assertIsNone(resume_publication(profile, receipt_store, can_publish=lambda: True))

            # Clean publication also finalizes receipt status to published
            receipt_clean = ReceiptStore(root / "state/shop_clean.json")
            with open_multi_repo_workspace(profile, "SHOP-43", 1) as ws_clean:
                patch_clean = apply_edits(
                    profile,
                    ws_clean.files_by_repo(),
                    [FileEdit("api", "src/handler.py", "return x + 1", "return x + 3")],
                )
                publish_multi_repo(profile, ws_clean.bases, patch_clean, "SHOP-43", 1, receipt_store=receipt_clean)
            self.assertEqual(receipt_clean.read()["status"], "published")

            # Startup helper recovers interrupted receipts automatically and skips locked tasks
            from autofixer.core.lease import LocalLease
            from autofixer.vcs.publish import recover_interrupted_publications

            state_dir = root / "state_recover"
            rs_rec = ReceiptStore(state_dir / "receipts" / f"{profile.id}.json")
            with open_multi_repo_workspace(profile, "SHOP-44", 1) as ws_rec:
                patch_rec = apply_edits(
                    profile,
                    ws_rec.files_by_repo(),
                    [
                        FileEdit("api", "src/handler.py", "return x + 1", "return x + 4"),
                        FileEdit("web", "src/client.ts", "VERSION = 1", "VERSION = 4"),
                    ],
                )
                with self.assertRaises(RuntimeError):
                    publish_multi_repo(
                        profile,
                        ws_rec.bases,
                        patch_rec,
                        "SHOP-44",
                        1,
                        receipt_store=rs_rec,
                        fail_after_repo="api",
                    )
            rec_out = recover_interrupted_publications(
                [profile],
                state_dir,
                lease_factory=lambda: LocalLease(state_dir / "leases"),
            )
            self.assertEqual(len(rec_out), 1)
            self.assertEqual(rec_out[0]["status"], "recovered")
            self.assertEqual(rs_rec.read()["status"], "published")
            web_ref_44 = git_run(profile.repos["web"].path, "for-each-ref", "--format=%(objectname)", "refs/heads/repair/shop-44-v1").decode().strip()
            self.assertTrue(web_ref_44)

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

    def test_workspace_exit_tolerates_base_drift_while_explicit_verify_enforces_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = self._make_profile(root)
            with open_multi_repo_workspace(profile, "SHOP-DRIFT", 1) as ws:
                (profile.repos["api"].path / "README.md").write_text("external commit\n", encoding="utf-8")
                git_run(profile.repos["api"].path, "add", "README.md")
                git_run(profile.repos["api"].path, "commit", "-m", "advance base")
                with self.assertRaises(ValueError) as cm:
                    ws.verify(check_bases=True)
                self.assertIn("base branch drifted", str(cm.exception))
            # Exiting the context manager after base drift must not raise

    def test_conflict_resolution_seed_and_fast_forward_merge_publish(self):
        from autofixer.vcs.hosting.base import push_branch_for_pr
        from autofixer.vcs.publish import (
            build_conflict_resolution_seed,
            has_conflict_markers,
            publish_merge_resolution,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "origin.git"
            git_run(root, "init", "--bare", str(remote))
            local = root / "app"
            _init_repo(local, {"src/clean.py": "C = 1\n", "src/conflict.py": "V = 1\n"}, branch="main")
            git_run(local, "remote", "add", "origin", str(remote))
            git_run(local, "push", "-u", "origin", "main")

            repo_cfg = RepoConfig(
                alias="app",
                path=local,
                base="origin/main",
                read_paths=("src/**",),
                delivery=DeliveryPolicy(mode="draft_pr", provider="forgejo", repo="org/app", target_branch="main"),
            )
            profile = ProjectProfile(
                id="cr",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": repo_cfg},
            )

            with open_multi_repo_workspace(profile, "CR-1", 1) as ws:
                patch = apply_edits(
                    profile,
                    ws.files_by_repo(),
                    [
                        FileEdit("app", "src/clean.py", "C = 1", "C = 2"),
                        FileEdit("app", "src/conflict.py", "V = 1", "V = 2"),
                    ],
                )
                pub = publish_multi_repo(profile, ws.bases, patch, "CR-1", 1)
                push_branch_for_pr(repo_cfg, pub.branch)

            # Advance origin/main with a conflicting change on src/conflict.py
            other = root / "other"
            git_run(root, "clone", "-b", "main", str(remote), str(other))
            (other / "src/conflict.py").write_text("V = 10\n", encoding="utf-8")
            git_run(other, "add", "src/conflict.py")
            git_run(other, "commit", "-m", "upstream conflict")
            git_run(other, "push", "origin", "main")

            with open_multi_repo_workspace(profile, "CR-1", 2) as ws2:
                seed = build_conflict_resolution_seed(repo_cfg, pub.branch, target_sha=ws2.bases["app"])
                self.assertIsNotNone(seed)
                assert seed is not None
                self.assertEqual(seed.clean_files, ("src/clean.py",))
                self.assertEqual(seed.conflicting_files, ("src/conflict.py",))
                self.assertEqual(seed.merged_files["src/clean.py"], "C = 2\n")
                self.assertTrue(has_conflict_markers(seed.merged_files["src/conflict.py"]))
                self.assertIn("+V = 2", seed.branch_diff_by_file["src/conflict.py"])

                # Unresolved markers are rejected
                bad_patch = PatchSet(files_by_repo={"app": dict(seed.merged_files)}, unified_diff="")
                with self.assertRaises(ValueError):
                    publish_merge_resolution(profile, pub.branch, {"app": seed.old_branch_sha}, ws2.bases, bad_patch)

                # Resolved tree creates a 2-parent merge commit and fast-forward pushes to origin without --force
                resolved_files = dict(seed.merged_files)
                resolved_files["src/conflict.py"] = "V = 12\n"
                good_patch = PatchSet(files_by_repo={"app": resolved_files}, unified_diff="")
                pub2 = publish_merge_resolution(profile, pub.branch, {"app": seed.old_branch_sha}, ws2.bases, good_patch)
                parents = git_run(local, "show", "-s", "--format=%P", pub2.commits["app"]).decode().strip().split()
                self.assertEqual(parents, [seed.old_branch_sha, ws2.bases["app"]])
                push_branch_for_pr(repo_cfg, pub.branch)

            chk = check_merge_conflicts(repo_cfg, pub.branch, fetch=True)
            self.assertFalse(chk.has_conflicts)
            self.assertFalse(chk.already_merged)

    def test_slashed_local_and_remote_base_branches_resolve_and_publish(self):
        from autofixer.vcs.workspace import check_repo_clean, resolve_base_ref, resolve_target_branch_name

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = root / "origin.git"
            git_run(root, "init", "--bare", str(remote))
            local = root / "app"
            _init_repo(local, {"src/mod.py": "VAL = 1\n"}, branch="team/sub-branch")
            git_run(local, "remote", "add", "origin", str(remote))
            git_run(local, "push", "-u", "origin", "team/sub-branch")

            # Local slashed branch must resolve to refs/heads/<branch>, not refs/remotes/team/sub-branch
            self.assertEqual(resolve_base_ref("team/sub-branch", local), "refs/heads/team/sub-branch")
            self.assertEqual(resolve_base_ref("origin/team/sub-branch", local), "refs/remotes/origin/team/sub-branch")

            local_cfg = RepoConfig(
                alias="app",
                path=local,
                base="team/sub-branch",
                read_paths=("src/**",),
            )
            remote_cfg = RepoConfig(
                alias="app",
                path=local,
                base="origin/team/sub-branch",
                read_paths=("src/**",),
            )
            self.assertEqual(resolve_target_branch_name(local_cfg), "team/sub-branch")
            self.assertEqual(resolve_target_branch_name(remote_cfg), "team/sub-branch")

            profile = ProjectProfile(
                id="slashed",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"app": local_cfg},
            )
            with open_multi_repo_workspace(profile, "SL-1", 1) as ws:
                patch = apply_edits(
                    profile,
                    ws.files_by_repo(),
                    [FileEdit("app", "src/mod.py", "VAL = 1", "VAL = 2")],
                )
                pub = publish_multi_repo(profile, ws.bases, patch, "SL-1", 1)
                self.assertIn("app", pub.commits)
                chk = check_merge_conflicts(local_cfg, pub.branch, fetch=False)
                self.assertFalse(chk.has_conflicts)
                self.assertFalse(chk.already_merged)

            missing_cfg = RepoConfig(alias="app", path=local, base="team/does-not-exist")
            with self.assertRaises(ValueError) as cm:
                check_repo_clean(missing_cfg)
            self.assertIn("refs/heads/team/does-not-exist", str(cm.exception))

    def test_publish_multi_repo_picks_next_unused_branch_suffix_on_rework(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_a = root / "a"
            repo_b = root / "b"
            _init_repo(repo_a, {"src/a.py": "A = 1\n"})
            _init_repo(repo_b, {"src/b.py": "B = 1\n"})
            profile = ProjectProfile(
                id="rework",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "a": RepoConfig(alias="a", path=repo_a, base="main", read_paths=("src/**",)),
                    "b": RepoConfig(alias="b", path=repo_b, base="main", read_paths=("src/**",)),
                },
            )
            with open_multi_repo_workspace(profile, "RW-96", 4) as ws1:
                p1 = apply_edits(
                    profile,
                    ws1.files_by_repo(),
                    [
                        FileEdit("a", "src/a.py", "A = 1", "A = 2"),
                        FileEdit("b", "src/b.py", "B = 1", "B = 2"),
                    ],
                )
                pub1 = publish_multi_repo(profile, ws1.bases, p1, "RW-96", 4)
            self.assertEqual(pub1.branch, "repair/rw-96-v4")

            # Rework with same task_version=4 must NOT fail with git update-ref exit 128
            with open_multi_repo_workspace(profile, "RW-96", 4) as ws2:
                p2 = apply_edits(
                    profile,
                    ws2.files_by_repo(),
                    [
                        FileEdit("a", "src/a.py", "A = 1", "A = 3"),
                        FileEdit("b", "src/b.py", "B = 1", "B = 3"),
                    ],
                )
                pub2 = publish_multi_repo(profile, ws2.bases, p2, "RW-96", 4)
            self.assertEqual(pub2.branch, "repair/rw-96-v4-r2")
            self.assertNotEqual(pub2.commits["a"], pub1.commits["a"])
            self.assertNotEqual(pub2.commits["b"], pub1.commits["b"])
            # Original branch must remain untouched
            old_a = git_run(repo_a, "rev-parse", "refs/heads/repair/rw-96-v4").decode().strip()
            self.assertEqual(old_a, pub1.commits["a"])
            new_b = git_run(repo_b, "rev-parse", "refs/heads/repair/rw-96-v4-r2").decode().strip()
            self.assertEqual(new_b, pub2.commits["b"])


if __name__ == "__main__":
    unittest.main()
