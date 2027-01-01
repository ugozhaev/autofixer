"""External operator-configured verification hook runner (JSON stdin -> JSON stdout)."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
from typing import Any

from ..core.resilience import classify_error
from ..core.security import redact_text
from ..vcs.workspace import path_matches_any

_ALLOWED_SCREENSHOT_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_MAX_SCREENSHOTS = 5
_MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class ExternalHookResult:
    ok: bool
    summary: str
    details: str = ""
    returncode: int = 0
    timed_out: bool = False
    infra_error: bool = False
    auth_expired: bool = False
    skipped: bool = False
    screenshots: tuple[str, ...] = ()


def match_ui_files(
    files: dict[str, Any] | list[str] | tuple[str, ...],
    patterns: tuple[str, ...],
) -> list[str]:
    """Return sorted list of repo-qualified or relative touched files matching `patterns`."""
    if not patterns:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    if isinstance(files, dict):
        for alias, rels in sorted(files.items()):
            items = rels.keys() if isinstance(rels, dict) else (rels if isinstance(rels, (list, tuple, set)) else ())
            for rel in sorted(str(x) for x in items):
                qpath = f"{alias}/{rel}"
                if qpath in seen:
                    continue
                if path_matches_any(rel, patterns) or path_matches_any(qpath, patterns):
                    seen.add(qpath)
                    matched.append(qpath)
    else:
        for raw in sorted(str(x) for x in files):
            clean = raw.strip().lstrip("/")
            if not clean or clean in seen:
                continue
            parts = clean.split("/", 1)
            rel_part = parts[1] if len(parts) == 2 else clean
            if path_matches_any(clean, patterns) or path_matches_any(rel_part, patterns):
                seen.add(clean)
                matched.append(clean)
    return matched


def validate_hook_screenshots(
    raw_paths: Any,
    screenshots_dir: Path | None,
) -> tuple[str, ...]:
    """Keep only verified regular image basenames directly inside `screenshots_dir` (no symlinks/traversal)."""
    if screenshots_dir is None or not isinstance(raw_paths, list):
        return ()
    if screenshots_dir.is_symlink():
        return ()
    try:
        root = screenshots_dir.resolve()
    except OSError:
        return ()
    if not root.is_dir():
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_paths:
        if len(out) >= _MAX_SCREENSHOTS:
            break
        if not isinstance(item, str):
            continue
        raw = item.strip()
        if not raw or "/" in raw or "\\" in raw or ".." in Path(raw).parts:
            continue
        cand = root / raw
        try:
            if cand.is_symlink():
                continue
            resolved = cand.resolve()
            rel = resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if "/" in rel:
            continue
        if resolved.suffix.lower() not in _ALLOWED_SCREENSHOT_EXTS:
            continue
        if not resolved.is_file():
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            continue
        if size <= 0 or size > _MAX_SCREENSHOT_BYTES:
            continue
        if rel not in seen:
            seen.add(rel)
            out.append(rel)
    return tuple(out)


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
    screenshots_dir: Path | None = None,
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
        auth_exp = (not ok) and bool(verdict.get("auth_expired"))
        skipped_flag = ok and bool(verdict.get("skipped"))
        shots = validate_hook_screenshots(verdict.get("screenshots"), screenshots_dir)
        infra = (not ok) and (
            explicit_infra
            or auth_exp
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
            auth_expired=auth_exp,
            skipped=skipped_flag,
            screenshots=shots,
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
