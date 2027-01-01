"""Shared infrastructure-outage classification, short transient retries, and durable backoff flags."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import subprocess
import time
from typing import Any, Callable, Literal, TypeVar
import urllib.error

ErrorKind = Literal["transient_infra", "auth_expired", "permanent"]
T = TypeVar("T")

_DEFAULT_BACKOFF_SCHEDULE: tuple[int, ...] = (120, 300, 900, 1800)

_TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})

_TRANSIENT_SUBSTRINGS: tuple[str, ...] = (
    "timed out",
    "timeoutexpired",
    "temporary failure in name resolution",
    "name or service not known",
    "could not resolve host",
    "nodename nor servname",
    "connection refused",
    "connection reset",
    "connection aborted",
    "remote end closed",
    "network is unreachable",
    "no route to host",
    "broken pipe",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "too many requests",
    "rate limit",
    "urlopen error",
    "ssl: unexpected_eof",
    "eof occurred in violation of protocol",
    "proxy healthcheck",
    "vpn/proxy",
    "ssh staging verify failed (rc=255)",
    "ssh isolated staging verify failed (rc=255)",
    "ssh prod log check failed (rc=255)",
    "kex_exchange_identification",
)

_LLM_TRANSIENT_SUBSTRINGS: tuple[str, ...] = (
    "overloaded",
    "capacity",
    "temporarily unavailable",
    "resource exhausted",
    "try again later",
    "rate_limit",
    "quota exceeded",
    "did not return a valid result",
    "upgrade your subscription",
    "increase your limits",
    "exited with status 3:",
    "resets in ",
    "502",
    "503",
    "504",
    "429",
)

_LLM_AUTH_EXPIRED_SUBSTRINGS: tuple[str, ...] = (
    "unauthorized",
    "invalid_api_key",
    "invalid api key",
    "authentication failed",
    "token expired",
    "expired token",
    "login required",
    "not logged in",
    "re-authenticate",
    "account suspended",
    "insufficient_quota",
    "billing",
)


def classify_error(
    exc: BaseException | None = None,
    *,
    text: str = "",
    returncode: int = 0,
    timed_out: bool = False,
    infra_flag: bool = False,
    llm_context: bool = False,
) -> ErrorKind:
    """Classify an external dependency failure into `transient_infra`, `auth_expired`, or `permanent`."""
    combined_parts: list[str] = []
    if text:
        combined_parts.append(str(text))
    if exc is not None:
        combined_parts.append(f"{type(exc).__name__}: {exc}")
        if isinstance(exc, subprocess.CalledProcessError):
            if exc.stderr:
                combined_parts.append(str(exc.stderr))
            if exc.stdout:
                combined_parts.append(str(exc.stdout))
    low = "\n".join(combined_parts).lower()

    if llm_context:
        if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 402, 403):
            return "auth_expired"
        if any(tok in low for tok in _LLM_AUTH_EXPIRED_SUBSTRINGS):
            return "auth_expired"

    if infra_flag or timed_out:
        return "transient_infra"

    if exc is not None:
        exc_name = type(exc).__name__
        if exc_name == "VpnPreflightError":
            return "transient_infra"
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code in _TRANSIENT_HTTP_CODES:
                return "transient_infra"
            return "permanent"
        if isinstance(
            exc,
            (
                TimeoutError,
                subprocess.TimeoutExpired,
                ConnectionError,
                urllib.error.URLError,
            ),
        ):
            return "transient_infra"

    if returncode == 255:
        return "transient_infra"

    if any(tok in low for tok in _TRANSIENT_SUBSTRINGS):
        return "transient_infra"

    if llm_context:
        if any(tok in low for tok in _LLM_TRANSIENT_SUBSTRINGS):
            return "transient_infra"
        # Empty/opaque author-container or provider CLI exit 1 without a permanent code/policy error
        if (
            "exited with status 1:" in low
            or "author container failed (rc=" in low
            or "all model tiers failed" in low
        ):
            return "transient_infra"

    return "permanent"


def retry_transient(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    delays: tuple[float, ...] = (1.0, 3.0),
    is_transient: Callable[[BaseException], bool] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute `fn` retrying only transient infrastructure errors with short exponential backoff."""
    attempts = max(1, int(max_attempts))
    checker = is_transient or (lambda exc: classify_error(exc) == "transient_infra")
    last_exc: BaseException | None = None
    for idx in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if idx + 1 >= attempts or not checker(exc):
                raise
            delay = delays[min(idx, len(delays) - 1)] if delays else 0.0
            if delay > 0:
                sleep_fn(delay)
    assert last_exc is not None
    raise last_exc


def compute_backoff_seconds(
    consecutive_failures: int,
    *,
    schedule: tuple[int, ...] = _DEFAULT_BACKOFF_SCHEDULE,
) -> int:
    """Return exponential backoff seconds capped at the final schedule step (default 30 min)."""
    if not schedule:
        return 120
    idx = max(0, int(consecutive_failures) - 1)
    return int(schedule[min(idx, len(schedule) - 1)])


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def read_backoff_flag(store: Any, flag_key: str) -> dict[str, Any] | None:
    """Read a JSON backoff payload from `runtime_flags`, or None if absent/malformed."""
    raw = store.get_flag(flag_key) if hasattr(store, "get_flag") else None
    if not raw:
        return None
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def is_backoff_active(store: Any, flag_key: str, *, now: datetime | None = None) -> bool:
    """Return True when a backoff flag exists and its `retry_after` timestamp is still in the future."""
    rec = read_backoff_flag(store, flag_key)
    if not rec:
        return False
    retry_dt = _parse_iso(str(rec.get("retry_after") or ""))
    if retry_dt is None:
        return False
    cur = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    return retry_dt > cur


def record_backoff_failure(
    store: Any,
    flag_key: str,
    *,
    reason: str = "",
    kind: ErrorKind = "transient_infra",
    now: datetime | None = None,
    schedule: tuple[int, ...] = _DEFAULT_BACKOFF_SCHEDULE,
) -> dict[str, Any]:
    """Increment consecutive outage count and store the next `retry_after` timestamp in `runtime_flags`."""
    cur = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    prev = read_backoff_flag(store, flag_key) or {}
    attempts = int(prev.get("attempts") or 0) + 1
    wait_s = compute_backoff_seconds(attempts, schedule=schedule)
    retry_after = (cur + timedelta(seconds=wait_s)).isoformat().replace("+00:00", "Z")
    payload: dict[str, Any] = {
        "attempts": attempts,
        "wait_seconds": wait_s,
        "retry_after": retry_after,
        "kind": kind,
        "reason": str(reason or "")[:240],
        "updated_at": cur.isoformat().replace("+00:00", "Z"),
    }
    if hasattr(store, "set_flag"):
        store.set_flag(flag_key, json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return payload


def clear_backoff_flag(store: Any, flag_key: str) -> bool:
    """Delete a backoff flag once the external dependency succeeds."""
    if hasattr(store, "delete_flag"):
        return bool(store.delete_flag(flag_key))
    return False
