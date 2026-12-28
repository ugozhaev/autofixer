from pathlib import Path
import tempfile
import unittest

from autofixer.cli import main as cli_main


class TestCliWiring(unittest.TestCase):
    def test_cli_status_and_validate_profile(self):
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            rc1 = cli_main(["validate-profile", "--profile", str(root / "examples/profile.single-repo.toml")])
            rc2 = cli_main(["status", "--profile", str(root / "examples/profile.single-repo.toml"), "--state-dir", tmp])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)


if __name__ == "__main__":
    unittest.main()
