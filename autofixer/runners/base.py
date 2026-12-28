"""Verification runner protocol and local isolated-directory runner for offline checks."""
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Protocol

from ..core.models import PatchSet, ProjectProfile, VerificationResult
from ..vcs.workspace import git_run


class VerificationRunner(Protocol):
    def verify(
        self,
        profile: ProjectProfile,
        bases: dict[str, str],
        patch: PatchSet,
    ) -> VerificationResult: ...


def _export_repo_tree(repo_root: Path, base_sha: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    archive = git_run(repo_root, "archive", "--format=tar", base_sha)
    subprocess.run(["tar", "-xf", "-", "-C", str(dest)], input=archive, check=True, timeout=30)


def _apply_overlay(dest: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run_shell_cmd(
    command: str,
    cwd: Path,
    timeout_s: int,
    *,
    extra_env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["sh", "-c", command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    out = (proc.stdout + "\n" + proc.stderr).strip()
    return proc.returncode == 0, out[-2000:]


class LocalSandboxRunner:
    """Runs repo verification inside clean temp exports (used inside offline autofixer-checks)."""

    def __init__(self, *, timeout_s: int = 60):
        self.timeout_s = timeout_s

    def verify(
        self,
        profile: ProjectProfile,
        bases: dict[str, str],
        patch: PatchSet,
    ) -> VerificationResult:
        details: dict[str, object] = {}
        repro_checked = False
        repro_failed_before = True
        repro_passed_after = True
        regression_passed = True

        with tempfile.TemporaryDirectory(prefix="autofixer-verify-") as tmp:
            root = Path(tmp)
            # Export all repos at base_sha first
            for alias, repo_cfg in profile.repos.items():
                _export_repo_tree(repo_cfg.path.resolve(), bases[alias], root / alias)

            # 1. If repro files/commands exist, verify repro FAILS before patch
            for alias, repo_cfg in profile.repos.items():
                repro_files = patch.repro_files_by_repo.get(alias) or {}
                repro_cmd = repo_cfg.repro_command or (repo_cfg.verify_commands[0] if repo_cfg.verify_commands else "")
                if repro_files and repro_cmd:
                    repro_checked = True
                    _apply_overlay(root / alias, repro_files)
                    repro_env = {"AUTOFIXER_REPRO_FILES": " ".join(sorted(repro_files.keys()))}
                    ok_before, out_before = _run_shell_cmd(repro_cmd, root / alias, self.timeout_s, extra_env=repro_env)
                    details[f"{alias}.repro_before"] = {"passed": ok_before, "output": out_before}
                    if ok_before:
                        repro_failed_before = False

            # 2. Apply candidate code patch
            for alias, changed in patch.files_by_repo.items():
                _apply_overlay(root / alias, changed)

            # 3. Re-run repro and full regression commands for every affected repo
            for alias in patch.affected_repos:
                repo_cfg = profile.repos[alias]
                repro_files = patch.repro_files_by_repo.get(alias) or {}
                repro_cmd = repo_cfg.repro_command or (repo_cfg.verify_commands[0] if repo_cfg.verify_commands else "")
                changed_list = sorted((patch.files_by_repo.get(alias) or {}).keys())
                step_env: dict[str, str] = {}
                if changed_list:
                    step_env["AUTOFIXER_CHANGED_FILES"] = " ".join(changed_list)
                if repro_files:
                    step_env["AUTOFIXER_REPRO_FILES"] = " ".join(sorted(repro_files.keys()))
                if repro_files and repro_cmd:
                    ok_after, out_after = _run_shell_cmd(
                        repro_cmd, root / alias, self.timeout_s, extra_env=step_env or None
                    )
                    details[f"{alias}.repro_after"] = {"passed": ok_after, "output": out_after}
                    if not ok_after:
                        repro_passed_after = False
                for idx, cmd in enumerate(repo_cfg.verify_commands):
                    ok, out = _run_shell_cmd(cmd, root / alias, self.timeout_s, extra_env=step_env or None)
                    details[f"{alias}.verify_{idx}"] = {"passed": ok, "output": out}
                    if not ok:
                        regression_passed = False

            # 4. Optional cross-repo integration command
            cross_ok = True
            if profile.cross_repo.integration_command:
                cross_ok, cross_out = _run_shell_cmd(profile.cross_repo.integration_command, root, self.timeout_s)
                details["cross_repo"] = {"passed": cross_ok, "output": cross_out}

        passed = (
            (not repro_checked or (repro_failed_before and repro_passed_after))
            and regression_passed
            and cross_ok
        )
        summary = (
            "all checks passed"
            if passed
            else f"verification failed (repro_before_failed={repro_failed_before}, "
            f"repro_after_passed={repro_passed_after}, regression={regression_passed}, cross_repo={cross_ok})"
        )
        return VerificationResult(
            passed=passed,
            repro_failed_before=repro_failed_before if repro_checked else False,
            repro_passed_after=repro_passed_after if repro_checked else False,
            regression_passed=regression_passed,
            cross_repo_passed=cross_ok,
            summary=summary,
            details=details,
        )
