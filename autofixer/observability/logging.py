"""Sanitized structured JSON logging to stdout/stderr."""
from datetime import datetime, timezone
import json
import logging
import sys
from typing import Any, TextIO

from ..core.security import redact_text, redact_value


class SanitizingJsonFormatter(logging.Formatter):
    """Formats every log record as a single JSON line with mandatory PII/secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname,
            "component": getattr(record, "component", record.name),
            "project": getattr(record, "project", ""),
            "run_id": getattr(record, "run_id", ""),
            "task_id": getattr(record, "task_id", ""),
            "stage": getattr(record, "stage", ""),
            "msg": redact_text(record.getMessage()),
        }
        details = getattr(record, "details", None)
        if details is not None:
            payload["details"] = redact_value(details)
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(level: str = "INFO", *, stream: TextIO | None = None) -> logging.Logger:
    logger = logging.getLogger("autofixer")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    logger.handlers.clear()
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(SanitizingJsonFormatter())
    logger.addHandler(handler)
    return logger


def get_logger(name: str = "autofixer") -> logging.Logger:
    return logging.getLogger(name)
