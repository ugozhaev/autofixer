import json
from pathlib import Path
import tempfile
import unittest

from autofixer.core.models import CrossRepoConfig, PatchSet, ProjectProfile, RepoConfig, TrackerConfig
from autofixer.runners.base import LocalSandboxRunner
from autofixer.runners.docker_runner import DockerCandidateRunner
from autofixer.vcs.workspace import git_run


def _make_git_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git_run(path, "init", "-b", "main")
    for rel, body in files.items():
        dest = path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
    git_run(path, "add", "-A")
    git_run(path, "commit", "-m", "init")
    return git_run(path, "rev-parse", "HEAD").decode().strip()


class TestDockerRunner(unittest.TestCase):
    def test_docker_candidate_command_enforces_network_none_and_strips_proxies(self):
        runner = DockerCandidateRunner()
        cmd, env = runner.build_command(Path("/tmp/work"), "python:3.13-bookworm")
        self.assertIn("docker/candidate.compose.yaml", cmd)
        compose_text = (Path(__file__).resolve().parents[2] / "docker/candidate.compose.yaml").read_text(encoding="utf-8")
        self.assertIn("network_mode: none", compose_text)
        self.assertIn("PYTHONDONTWRITEBYTECODE", compose_text)
        for key in env:
            self.assertFalse(key.upper().endswith("_PROXY"))
            self.assertNotIn("VPN", key.upper())

    def test_local_sandbox_verifies_repro_fails_before_and_passes_after_with_cross_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b_api = _make_git_repo(
                root / "api",
                {
                    "src/math_ops.py": "def add(a, b):\n    return a - b\n",
                    "tests/test_base.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            b_web = _make_git_repo(
                root / "web",
                {
                    "src/version.py": "API_VER = 1\n",
                    "tests/test_w.py": "import unittest\nclass W(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            profile = ProjectProfile(
                id="demo",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=root / "api",
                        base="main",
                        edit_paths=("src/**/*.py",),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                    "web": RepoConfig(
                        alias="web",
                        path=root / "web",
                        base="main",
                        edit_paths=("src/**/*.py",),
                        verify_commands=("python3 -m unittest discover -s tests",),
                    ),
                },
                cross_repo=CrossRepoConfig(
                    integration_command="python3 -c \"import sys; sys.path[:0]=['api','web']; from src.math_ops import add; assert add(2,3)==5\""
                ),
            )
            repro = {
                "api": {
                    "tests/test_repro.py": (
                        "import unittest\nfrom src.math_ops import add\n"
                        "class R(unittest.TestCase):\n    def test_repro(self): self.assertEqual(add(2, 3), 5)\n"
                    )
                }
            }
            patch_good = PatchSet(
                files_by_repo={"api": {"src/math_ops.py": "def add(a, b):\n    return a + b\n"}},
                repro_files_by_repo=repro,
            )
            res = LocalSandboxRunner().verify(profile, {"api": b_api, "web": b_web}, patch_good)
            self.assertTrue(res.passed)
            self.assertTrue(res.repro_failed_before)
            self.assertTrue(res.repro_passed_after)
            self.assertTrue(res.regression_passed)
            self.assertTrue(res.cross_repo_passed)

            # DockerCandidateRunner delegates to offline command executor cleanly
            docker_runner = DockerCandidateRunner(
                exec_fn=lambda cmd, payload, env: json.dumps(
                    {
                        "results": [
                            {
                                "name": step["name"],
                                "passed": not step["name"].endswith(".repro_before"),
                                "output": "ok",
                            }
                            for step in json.loads(payload)["steps"]
                        ]
                    }
                )
            )
            dres = docker_runner.verify(profile, {"api": b_api, "web": b_web}, patch_good)
            self.assertTrue(dres.passed)

    def test_repro_steps_pass_autofixer_repro_files_and_report_unexpected_base_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b_api = _make_git_repo(
                root / "api",
                {
                    "src/math_ops.py": "def add(a, b):\n    return a - b\n",
                    "tests/test_base.py": "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                },
            )
            profile = ProjectProfile(
                id="demo",
                tracker=TrackerConfig(board_id="b1", type="memory"),
                repos={
                    "api": RepoConfig(
                        alias="api",
                        path=root / "api",
                        base="main",
                        edit_paths=("src/**/*.py",),
                        repro_command="PYTHONPATH=. python3 -B -m unittest $AUTOFIXER_REPRO_FILES",
                        verify_commands=("PYTHONPATH=. python3 -B -m unittest tests/test_base.py",),
                    ),
                },
            )
            repro = {
                "api": {
                    "tests/test_repro_bug.py": (
                        "import unittest\nfrom src.math_ops import add\n"
                        "class R(unittest.TestCase):\n    def test_repro(self): self.assertEqual(add(2, 3), 5)\n"
                    )
                }
            }
            patch_good = PatchSet(
                files_by_repo={"api": {"src/math_ops.py": "def add(a, b):\n    return a + b\n"}},
                repro_files_by_repo=repro,
            )

            # LocalSandboxRunner exports AUTOFIXER_REPRO_FILES so repro_command runs the new repro file
            lres = LocalSandboxRunner().verify(profile, {"api": b_api}, patch_good)
            self.assertTrue(lres.passed, lres.summary)
            self.assertTrue(lres.repro_failed_before)
            self.assertTrue(lres.repro_passed_after)

            # DockerCandidateRunner passes AUTOFIXER_REPRO_FILES and reports clear diagnostics when repro_before passes unexpectedly
            seen_cmds: list[list[str]] = []

            def fake_exec(cmd, payload, env):
                seen_cmds.append(list(cmd))
                steps = json.loads(payload)["steps"]
                return json.dumps(
                    {
                        "results": [
                            {
                                "name": step["name"],
                                "passed": True,
                                "output": "Ran 1 test in 0.001s\nOK",
                            }
                            for step in steps
                        ]
                    }
                )

            docker_runner = DockerCandidateRunner(exec_fn=fake_exec)
            dres = docker_runner.verify(profile, {"api": b_api}, patch_good)
            self.assertFalse(dres.passed)
            self.assertFalse(dres.repro_failed_before)
            self.assertTrue(dres.repro_passed_after)
            self.assertIn("api.repro_before", dres.summary)
            self.assertIn("tests/test_repro_bug.py", dres.summary)
            self.assertIn("AUTOFIXER_REPRO_FILES=tests/test_repro_bug.py", seen_cmds[0])


if __name__ == "__main__":
    unittest.main()
