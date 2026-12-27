"""Read-only log monitor sources (file tail, docker logs, ClickHouse logs, Sentry issues)."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable
import urllib.request

from ...core.models import ErrorEvent, MonitorConfig
from ...core.security import redact_text
from ..base import compute_error_fingerprint


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _collect_snippet(lines: list[str], idx: int, pat: re.Pattern[str]) -> str:
    chunk = [lines[idx]]
    for follow in lines[idx + 1 : idx + 6]:
        if pat.search(follow):
            break
        if follow.startswith((" ", "\t", "File ", "Caused by", "at ")):
            chunk.append(follow)
        else:
            break
    return "\n".join(chunk)


class FileTailSource:
    """Scans a local log file for matching explicit error blocks."""

    def fetch_errors(self, config: MonitorConfig) -> list[ErrorEvent]:
        path = Path(config.path)
        if not path.is_file() or path.is_symlink():
            return []
        pat = re.compile(config.pattern)
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        grouped: dict[str, list[str]] = {}
        for idx, line in enumerate(lines):
            if not pat.search(line):
                continue
            snippet = _collect_snippet(lines, idx, pat)
            err_type = _extract_error_type(line)
            fp = compute_error_fingerprint(config.name, err_type, snippet)
            grouped.setdefault(fp, []).append(snippet)
        events: list[ErrorEvent] = []
        now = _now_iso()
        for fp, snippets in grouped.items():
            sample = redact_text(snippets[0])
            first_line = sample.splitlines()[0]
            events.append(
                ErrorEvent(
                    source="file_tail",
                    service=config.name,
                    error_type=_extract_error_type(first_line),
                    message=first_line,
                    stacktrace=sample,
                    fingerprint=fp,
                    occurred_at=now,
                    count=len(snippets),
                )
            )
        return events


class DockerLogsSource:
    def __init__(self, *, run_fn: Callable[[list[str]], str] | None = None):
        self._run_fn = run_fn

    def fetch_errors(self, config: MonitorConfig) -> list[ErrorEvent]:
        cmd = ["docker", "logs", "--tail", "200", config.path]
        output = (
            self._run_fn(cmd)
            if self._run_fn is not None
            else subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=15)
        )
        pat = re.compile(config.pattern)
        grouped: dict[str, list[str]] = {}
        lines = output.splitlines()
        for idx, line in enumerate(lines):
            if not pat.search(line):
                continue
            snippet = _collect_snippet(lines, idx, pat)
            err_type = _extract_error_type(line)
            fp = compute_error_fingerprint(config.name, err_type, snippet)
            grouped.setdefault(fp, []).append(snippet)
        now = _now_iso()
        return [
            ErrorEvent(
                source="docker_logs",
                service=config.name,
                error_type=_extract_error_type(redact_text(items[0]).splitlines()[0]),
                message=redact_text(items[0]).splitlines()[0],
                stacktrace=redact_text(items[0]),
                fingerprint=fp,
                occurred_at=now,
                count=len(items),
            )
            for fp, items in grouped.items()
        ]


class ClickHouseLogsSource:
    def __init__(self, *, http_call: Callable[[str, str], list[dict[str, Any]]] | None = None):
        self._http_call = http_call

    def fetch_errors(self, config: MonitorConfig) -> list[ErrorEvent]:
        if self._http_call is not None:
            rows = self._http_call(config.endpoint, config.query)
        else:
            req = urllib.request.Request(
                config.endpoint,
                data=(config.query + " FORMAT JSONEachRow").encode("utf-8"),
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                rows = [json.loads(line) for line in resp.read().decode("utf-8").splitlines() if line.strip()]
        now = _now_iso()
        events = []
        for row in rows:
            service = str(row.get("service", config.name))
            err_type = str(row.get("error_type", "Error"))
            msg = redact_text(str(row.get("message", "")))
            trace = redact_text(str(row.get("stacktrace", msg)))
            fp = compute_error_fingerprint(service, err_type, trace)
            events.append(
                ErrorEvent(
                    source="clickhouse_logs",
                    service=service,
                    error_type=err_type,
                    message=msg,
                    stacktrace=trace,
                    fingerprint=fp,
                    occurred_at=str(row.get("occurred_at", now)),
                    count=int(row.get("count", 1)),
                )
            )
        return events


class SentryIssuesSource:
    def __init__(self, *, http_call: Callable[[str, dict[str, str]], list[dict[str, Any]]] | None = None):
        self._http_call = http_call

    def fetch_errors(self, config: MonitorConfig) -> list[ErrorEvent]:
        headers = {"Accept": "application/json"}
        if config.token_env:
            tok = os.environ.get(config.token_env, "").strip()
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        if self._http_call is not None:
            issues = self._http_call(config.endpoint, headers)
        else:
            req = urllib.request.Request(config.endpoint, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                issues = json.loads(resp.read().decode("utf-8"))
        now = _now_iso()
        events = []
        for item in issues:
            err_type = str((item.get("metadata") or {}).get("type") or item.get("type") or "SentryError")
            title = redact_text(str(item.get("title", "")))
            culprit = redact_text(str(item.get("culprit", "")))
            trace = f"{title}\n{culprit}".strip()
            fp = compute_error_fingerprint(config.name, err_type, trace)
            events.append(
                ErrorEvent(
                    source="sentry_issues",
                    service=config.name,
                    error_type=err_type,
                    message=title,
                    stacktrace=trace,
                    fingerprint=fp,
                    occurred_at=str(item.get("lastSeen", now)),
                    count=int(item.get("count", 1)),
                )
            )
        return events


def _extract_error_type(line: str) -> str:
    m = re.search(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Panic|Fault))\b", line)
    return m.group(1) if m else "RuntimeError"
