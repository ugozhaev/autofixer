"""Pluggable log/error monitor protocol and normalized error fingerprinting."""
import hashlib
import re
from typing import Protocol

from ..core.models import ErrorEvent, MonitorConfig
from ..core.security import redact_text

_HEX_RE = re.compile(r"0x[0-9a-f]+", re.I)
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_NUM_RE = re.compile(r"\b\d{4,}\b")


def normalize_for_fingerprint(text: str) -> str:
    cleaned = redact_text(text)
    cleaned = _ISO_TS_RE.sub("<TS>", cleaned)
    cleaned = _UUID_RE.sub("<UUID>", cleaned)
    cleaned = _HEX_RE.sub("<HEX>", cleaned)
    cleaned = _NUM_RE.sub("<NUM>", cleaned)
    return " ".join(cleaned.split()).strip().lower()


def compute_error_fingerprint(service: str, error_type: str, stacktrace_or_msg: str) -> str:
    lines = [normalize_for_fingerprint(line) for line in stacktrace_or_msg.splitlines() if line.strip()]
    key_material = f"{service.strip().lower()}|{error_type.strip().lower()}|" + "\n".join(lines[:6])
    return hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:32]


class LogMonitorSource(Protocol):
    def fetch_errors(self, config: MonitorConfig) -> list[ErrorEvent]: ...
