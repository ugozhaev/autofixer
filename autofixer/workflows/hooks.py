"""External operator-configured verification hook runner (JSON stdin -> JSON stdout)."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from typing import Any

from ..core.resilience import classify_error
from ..core.security import redact_text


@dataclass(frozen=True)
class ExternalHookResult:
    ok: bool
    summary: str
    details: str = ""
    returncode: int = 0
    timed_out: bool = False
    infra_error: bool = False


def _parse_json_verdict(stdout: str) -> dict[str, Any] | None:
    text = (stdout or "").strip()
    if not text:
        return None
    # Try whole stdout first, then scan backwards line-by-line for a trailing JSON object.
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and "ok" in parsed:
            return parsed
    except Exception:
        pass
    for line in reversed(text.splitlines()):
        ln = line.strip()
        if not ln.startswith("{"):
            continue
        try:
            parsed = json.loads(ln)
            if isinstance(parsed, dict) and "ok" in parsed:
                return parsed
        except Exception:
            continue
    return None


def run_external_check_hook(
    cmd: str,
    payload: dict[str, Any],
    *,
    timeout_s: int = 300,
    cwd: Path | None = None,
) -> ExternalHookResult:
    """Execute an external operator check command passing JSON on stdin and parsing a JSON verdict."""
    command = (cmd or "").strip()
    if not command:
        return ExternalHookResult(ok=True, summary="no external hook configured", returncode=0)

    stdin_data = json.dumps(payload, ensure_ascii=False)
    try:
        proc = subprocess.run(
            ["bash", "-lc", command],
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout_s)),
            cwd=str(cwd) if cwd is not None else None,
        )
    except subprocess.TimeoutExpired as exc:
        out_tail = redact_text(str(exc.stdout or "")[-400:] + " " + str(exc.stderr or "")[-400:]).strip()
        return ExternalHookResult(
            ok=False,
            summary=f"External check timed out after {timeout_s}s",
            details=out_tail,
            returncode=-1,
            timed_out=True,
            infra_error=True,
        )
    except OSError as exc:
        return ExternalHookResult(
            ok=False,
            summary=redact_text(f"External check failed to start: {exc}")[:240],
            details="",
            returncode=-1,
            infra_error=True,
        )

    verdict = _parse_json_verdict(proc.stdout or "")
    if verdict is not None:
        ok = bool(verdict.get("ok")) and proc.returncode == 0
        raw_sum = str(verdict.get("summary") or "").strip()
        raw_det = str(verdict.get("details") or "").strip()
        if not raw_sum:
            raw_sum = "external check passed" if ok else f"external check failed (rc={proc.returncode})"
        explicit_infra = bool(verdict.get("infra_error"))
        infra = (not ok) and (
            explicit_infra
            or classify_error(
                text=f"{raw_sum}\n{raw_det}",
                returncode=int(proc.returncode),
                infra_flag=explicit_infra,
            )
            == "transient_infra"
        )
        return ExternalHookResult(
            ok=ok,
            summary=redact_text(raw_sum)[:300],
            details=redact_text(raw_det)[:2000],
            returncode=int(proc.returncode),
            infra_error=infra,
        )

    combined = ((proc.stdout or "").strip() + "\n" + (proc.stderr or "").strip()).strip()
    tail = redact_text(combined[-1000:]) if combined else ""
    ok = proc.returncode == 0
    summary = (tail.splitlines()[-1][:260] if tail else ("external check passed" if ok else f"external check exited {proc.returncode}"))
    infra = (not ok) and (
        classify_error(text=combined, returncode=int(proc.returncode)) == "transient_infra"
    )
    return ExternalHookResult(
        ok=ok,
        summary=summary,
        details=tail,
        returncode=int(proc.returncode),
        infra_error=infra,
    )
