"""Guardrails for self-repair mode: isolated copy, frozen safety gates, no live mutation."""
from pathlib import Path

from ..core.models import PatchSet, ProjectProfile
from ..vcs.workspace import path_matches_any

FROZEN_SAFETY_PATTERNS = (
    "autofixer/core/security.py",
    "autofixer/core/runtime_deploy.py",
    "autofixer/workflows/self_repair.py",
    "docker/candidate.compose.yaml",
    "tests/test_repo_hygiene.py",
    "check.sh",
)


class SelfRepairViolation(ValueError):
    pass


class SelfRepairGuard:
    """Ensures autofixer self-repair never mutates the live installation or weakens safety gates."""

    def __init__(self, live_install_root: Path | None = None):
        self.live_install_root = (live_install_root or Path(__file__).resolve().parents[2]).resolve()

    def validate_profile(self, profile: ProjectProfile) -> None:
        if profile.mode != "self_repair":
            return
        for alias, repo in profile.repos.items():
            target = repo.path.resolve()
            if target == self.live_install_root or target.is_relative_to(self.live_install_root):
                raise SelfRepairViolation(
                    f"self-repair repo {alias!r} must be an isolated clone outside live install {self.live_install_root}"
                )
            if not repo.verify_commands:
                raise SelfRepairViolation(f"self-repair repo {alias!r} must define frozen verify_commands")

    def validate_patch(self, profile: ProjectProfile, patch: PatchSet) -> None:
        if profile.mode != "self_repair":
            return
        for alias, files in patch.files_by_repo.items():
            for rel in files:
                if path_matches_any(rel, FROZEN_SAFETY_PATTERNS):
                    raise SelfRepairViolation(
                        f"self-repair patch cannot modify frozen safety/gate path: {alias}/{rel}"
                    )
