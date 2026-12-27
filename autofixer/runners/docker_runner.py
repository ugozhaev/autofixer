"""Offline Docker candidate runner (`network_mode: none`, zero credentials)."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable

from ..core.models import PatchSet, ProjectProfile, VerificationResult
from .base import _apply_overlay, _export_repo_tree

CANDIDATE_BOOTSTRAP = """
import json, subprocess, sys
packet = json.load(sys.stdin)
results = []
for step in packet['steps']:
    proc = subprocess.run(['sh', '-c', step['cmd']], cwd=step['cwd'], capture_output=True, text=True, timeout=step['timeout'])
    results.append({
        'name': step['name'],
        'passed': proc.returncode == 0,
        'output': (proc.stdout + '\\n' + proc.stderr).strip()[-2000:],
    })
print(json.dumps({'results': results}))
"""


class DockerCandidateRunner:
    """Executes verification commands inside strictly offline `autofixer-candidate` container."""

    def __init__(
        self,
        *,
        compose_root: Path | None = None,
        timeout_s: int = 120,
        exec_fn: Callable[[list[str], str, dict[str, str]], str] | None = None,
    ):
        self.compose_root = compose_root or Path(__file__).resolve().parents[2]
        self.timeout_s = timeout_s
        self._exec_fn = exec_fn

    def build_command(self, workspace_dir: Path, image: str) -> tuple[list[str], dict[str, str]]:
        # Never forward proxy or VPN environment variables to the candidate container.
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().endswith("_PROXY") and "VPN" not in k.upper()
        }
        env["AUTOFIXER_CANDIDATE_IMAGE"] = image
        cmd = [
            "docker",
            "compose",
            "-f",
            "docker/candidate.compose.yaml",
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--network",
            "none",
            "-v",
            f"{workspace_dir.resolve()}:/work:ro",
            "autofixer-candidate",
            "python3",
            "-B",
            "-s",
            "-c",
            CANDIDATE_BOOTSTRAP,
        ]
        return cmd, env

    def _run_steps(self, workdir: Path, image: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not steps:
            return []
        cmd, env = self.build_command(workdir, image)
        payload = json.dumps({"steps": steps})
        if self._exec_fn is not None:
            raw = self._exec_fn(cmd, payload, env)
        else:
            raw = subprocess.check_output(
                cmd,
                cwd=self.compose_root,
                env=env,
                input=payload,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout_s + 30,
            )
        parsed = json.loads(raw)
        return list(parsed["results"])

    def verify(
        self,
        profile: ProjectProfile,
        bases: dict[str, str],
        patch: PatchSet,
    ) -> VerificationResult:
        details: dict[str, Any] = {}
        repro_checked = False
        repro_failed_before = True
        repro_passed_after = True
        regression_passed = True
        cross_ok = True

        with tempfile.TemporaryDirectory(prefix="autofixer-cand-") as tmp:
            root = Path(tmp)
            for alias, repo_cfg in profile.repos.items():
                _export_repo_tree(repo_cfg.path.resolve(), bases[alias], root / alias)

            # 1. Repro before patch (must fail)
            for alias, repo_cfg in profile.repos.items():
                repro_files = patch.repro_files_by_repo.get(alias) or {}
                repro_cmd = repo_cfg.repro_command or (repo_cfg.verify_commands[0] if repo_cfg.verify_commands else "")
                if repro_files and repro_cmd:
                    repro_checked = True
                    _apply_overlay(root / alias, repro_files)
                    res = self._run_steps(
                        root,
                        repo_cfg.candidate_image,
                        [{"name": f"{alias}.repro_before", "cmd": repro_cmd, "cwd": f"/work/{alias}", "timeout": self.timeout_s}],
                    )[0]
                    details[res["name"]] = res
                    if res["passed"]:
                        repro_failed_before = False

            # 2. Apply candidate edits
            for alias, changed in patch.files_by_repo.items():
                _apply_overlay(root / alias, changed)

            # 3. Repro after + regression per affected repo
            for alias in patch.affected_repos:
                repo_cfg = profile.repos[alias]
                steps: list[dict[str, Any]] = []
                repro_files = patch.repro_files_by_repo.get(alias) or {}
                repro_cmd = repo_cfg.repro_command or (repo_cfg.verify_commands[0] if repo_cfg.verify_commands else "")
                if repro_files and repro_cmd:
                    steps.append({"name": f"{alias}.repro_after", "cmd": repro_cmd, "cwd": f"/work/{alias}", "timeout": self.timeout_s})
                for idx, cmd in enumerate(repo_cfg.verify_commands):
                    steps.append({"name": f"{alias}.verify_{idx}", "cmd": cmd, "cwd": f"/work/{alias}", "timeout": self.timeout_s})
                for res in self._run_steps(root, repo_cfg.candidate_image, steps):
                    details[res["name"]] = res
                    if res["name"].endswith(".repro_after") and not res["passed"]:
                        repro_passed_after = False
                    elif ".verify_" in res["name"] and not res["passed"]:
                        regression_passed = False

            # 4. Cross-repo integration check
            if profile.cross_repo.integration_command:
                res = self._run_steps(
                    root,
                    profile.cross_repo.candidate_image,
                    [{"name": "cross_repo", "cmd": profile.cross_repo.integration_command, "cwd": "/work", "timeout": self.timeout_s}],
                )[0]
                details["cross_repo"] = res
                cross_ok = bool(res["passed"])

        passed = (
            (not repro_checked or (repro_failed_before and repro_passed_after))
            and regression_passed
            and cross_ok
        )
        return VerificationResult(
            passed=passed,
            repro_failed_before=repro_failed_before if repro_checked else False,
            repro_passed_after=repro_passed_after if repro_checked else False,
            regression_passed=regression_passed,
            cross_repo_passed=cross_ok,
            summary="offline candidate checks passed" if passed else "offline candidate checks failed",
            details=details,
        )
