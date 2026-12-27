"""External operator-supplied oracle plugin runner (loaded strictly outside repo roots)."""
import importlib.util
from pathlib import Path

from ..core.models import PatchSet, ProjectProfile, VerificationResult


class ExternalPluginRunner:
    """Loads an external Python oracle plugin without introducing domain logic into core."""

    def __init__(self, plugin_path: Path, *, symbol: str = "create_runner"):
        self.plugin_path = Path(plugin_path)
        self.symbol = symbol
        self._delegate = None

    def _load(self, profile: ProjectProfile):
        if self.plugin_path.is_symlink() or not self.plugin_path.is_file():
            raise ValueError(f"external plugin file required (no symlinks): {self.plugin_path}")
        resolved = self.plugin_path.resolve()
        for repo in profile.repos.values():
            if resolved.is_relative_to(repo.path.resolve()):
                raise ValueError("oracle plugin cannot live inside a target repository")
        if self._delegate is None:
            spec = importlib.util.spec_from_file_location("autofixer_external_oracle", resolved)
            if spec is None or spec.loader is None:
                raise ValueError(f"cannot load plugin module: {resolved}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            factory = getattr(module, self.symbol, None)
            if not callable(factory):
                raise ValueError(f"plugin missing callable {self.symbol!r}")
            self._delegate = factory(profile)
        return self._delegate

    def verify(
        self,
        profile: ProjectProfile,
        bases: dict[str, str],
        patch: PatchSet,
    ) -> VerificationResult:
        delegate = self._load(profile)
        raw = delegate.verify(profile, bases, patch)
        if isinstance(raw, VerificationResult):
            return raw
        if not isinstance(raw, dict) or type(raw.get("passed")) is not bool:
            raise ValueError("invalid verdict returned by external oracle plugin")
        return VerificationResult(
            passed=raw["passed"],
            repro_failed_before=bool(raw.get("repro_failed_before", False)),
            repro_passed_after=bool(raw.get("repro_passed_after", False)),
            regression_passed=bool(raw.get("regression_passed", raw["passed"])),
            cross_repo_passed=bool(raw.get("cross_repo_passed", True)),
            summary=str(raw.get("summary", "")),
            details=dict(raw.get("details") or {}),
        )
