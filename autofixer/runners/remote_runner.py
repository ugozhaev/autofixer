"""Remote isolated runner client for target environments hosted on external servers."""
import json
import os
from typing import Any, Callable
import urllib.error
import urllib.request

from ..core.json_utils import loads_strict
from ..core.models import PatchSet, ProjectProfile, VerificationResult


class RemoteRunner:
    """Delegates verification over authenticated HTTP to a remote sandbox worker."""

    def __init__(
        self,
        url: str,
        *,
        token_env: str = "",
        timeout_s: int = 120,
        http_call: Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]] | None = None,
    ):
        self.url = url.rstrip("/")
        self.token_env = token_env
        self.timeout_s = timeout_s
        self._http_call = http_call

    def verify(
        self,
        profile: ProjectProfile,
        bases: dict[str, str],
        patch: PatchSet,
    ) -> VerificationResult:
        payload = {
            "project_id": profile.id,
            "bases": bases,
            "files_by_repo": patch.files_by_repo,
            "repro_files_by_repo": patch.repro_files_by_repo,
        }
        headers = {"Content-Type": "application/json"}
        if self.token_env:
            token = os.environ.get(self.token_env, "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"

        if self._http_call is not None:
            raw = self._http_call(f"{self.url}/verify", payload, headers)
        else:
            req = urllib.request.Request(
                f"{self.url}/verify",
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    raw = loads_strict(resp.read())
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise RuntimeError(f"remote runner failed: {exc}") from exc

        if not isinstance(raw, dict) or type(raw.get("passed")) is not bool:
            raise ValueError("remote runner returned malformed verdict")
        return VerificationResult(
            passed=raw["passed"],
            repro_failed_before=bool(raw.get("repro_failed_before", False)),
            repro_passed_after=bool(raw.get("repro_passed_after", False)),
            regression_passed=bool(raw.get("regression_passed", raw["passed"])),
            cross_repo_passed=bool(raw.get("cross_repo_passed", True)),
            summary=str(raw.get("summary", "")),
            details=dict(raw.get("details") or {}),
        )
