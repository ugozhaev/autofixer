"""Optional scrubbed Sentry crash hook for unhandled exceptions in autofixer itself."""
import json
import traceback
from typing import Any, Callable
import urllib.parse
import urllib.request
from uuid import uuid4

from ...core.security import redact_text, redact_value


class SentryHook:
    """Zero-dependency Sentry envelope sender with mandatory secret/PII scrubbing."""

    def __init__(
        self,
        dsn: str,
        *,
        environment: str = "production",
        http_post: Callable[[str, dict[str, Any], dict[str, str]], None] | None = None,
    ):
        self.dsn = dsn.strip()
        self.environment = environment
        self._http_post = http_post
        parsed = urllib.parse.urlparse(self.dsn)
        if not parsed.scheme or not parsed.hostname or not parsed.username:
            raise ValueError("invalid Sentry DSN")
        project_id = parsed.path.strip("/")
        if not project_id:
            raise ValueError("Sentry DSN missing project ID")
        port_part = f":{parsed.port}" if parsed.port else ""
        self.store_url = f"{parsed.scheme}://{parsed.hostname}{port_part}/api/{project_id}/store/"
        self.auth_header = f"Sentry sentry_version=7, sentry_client=autofixer/0.1, sentry_key={parsed.username}"

    def build_event(self, exc: BaseException, *, tags: dict[str, str] | None = None) -> dict[str, Any]:
        tb = redact_text("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        return {
            "event_id": uuid4().hex,
            "level": "error",
            "environment": self.environment,
            "platform": "python",
            "message": redact_text(f"{type(exc).__name__}: {exc}"),
            "tags": redact_value(tags or {}),
            "extra": {"traceback": tb[:8000]},
        }

    def capture_exception(self, exc: BaseException, *, tags: dict[str, str] | None = None) -> bool:
        try:
            payload = self.build_event(exc, tags=tags)
            headers = {"Content-Type": "application/json", "X-Sentry-Auth": self.auth_header}
            if self._http_post is not None:
                self._http_post(self.store_url, payload, headers)
                return True
            req = urllib.request.Request(
                self.store_url,
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status < 400
        except Exception:
            return False
