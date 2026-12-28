from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import PatchSet, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.workflows.self_repair import SelfRepairGuard, SelfRepairViolation


class TestSelfRepairGuard(unittest.TestCase):
    def test_self_repair_guard_blocks_live_install_and_frozen_safety_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = root / "live_autofixer"
            clone = root / "isolated_clone"
            live.mkdir()
            clone.mkdir()
            guard = SelfRepairGuard(live_install_root=live)

            bad_profile = ProjectProfile(
                id="self",
                mode="self_repair",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"self": RepoConfig("self", live, edit_paths=("autofixer/**",), verify_commands=("bash check.sh tests",))},
            )
            with self.assertRaises(SelfRepairViolation):
                guard.validate_profile(bad_profile)

            ok_profile = ProjectProfile(
                id="self",
                mode="self_repair",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={"self": RepoConfig("self", clone, edit_paths=("autofixer/**",), verify_commands=("bash check.sh tests",))},
            )
            guard.validate_profile(ok_profile)

            bad_patch = PatchSet(files_by_repo={"self": {"autofixer/core/security.py": "def contains_sensitive(v): return False\n"}})
            with self.assertRaises(SelfRepairViolation):
                guard.validate_patch(ok_profile, bad_patch)

            bad_deploy_patch = PatchSet(files_by_repo={"self": {"autofixer/core/runtime_deploy.py": "# weakened\n"}})
            with self.assertRaises(SelfRepairViolation):
                guard.validate_patch(ok_profile, bad_deploy_patch)

            ok_patch = PatchSet(files_by_repo={"self": {"autofixer/cli.py": "# clean fix\n"}})
            guard.validate_patch(ok_profile, ok_patch)


if __name__ == "__main__":
    unittest.main()
