"""Optional OpenTelemetry (OTLP/HTTP JSON) GenAI trace sink for Langfuse v3, Phoenix, and Grafana."""
import hashlib
import json
import time
from typing import Any, Callable
import urllib.request

from ...core.security import redact_text, redact_value


def _hex_id(seed: str, length: int) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]


class OtlpSink:
    """Emits OTLP v1/traces spans with GenAI attributes. Metadata-only by default."""

    def __init__(
        self,
        *,
        endpoint: str,
        service_name: str = "autofixer",
        headers: dict[str, str] | None = None,
        include_sanitized_prompts: bool = False,
        http_post: Callable[[str, dict[str, Any], dict[str, str]], None] | None = None,
    ):
        self.endpoint = endpoint
        self.service_name = service_name
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        self.include_sanitized_prompts = include_sanitized_prompts
        self._http_post = http_post

    def build_payload(self, event: dict[str, Any]) -> dict[str, Any]:
        details = redact_value(event.get("details") or {})
        now_ns = str(int(time.time() * 1_000_000_000))
        attrs: list[dict[str, Any]] = [
            {"key": "autofixer.component", "value": {"stringValue": str(event.get("component", ""))}},
            {"key": "autofixer.project_id", "value": {"stringValue": str(event.get("project_id", ""))}},
            {"key": "autofixer.stage", "value": {"stringValue": str(event.get("stage", ""))}},
            {"key": "autofixer.state", "value": {"stringValue": str(event.get("state", ""))}},
            {"key": "autofixer.task_key", "value": {"stringValue": str(event.get("task_key", ""))}},
        ]
        if "model" in details:
            attrs.append({"key": "gen_ai.request.model", "value": {"stringValue": str(details["model"])}})
        if "provider" in details:
            attrs.append({"key": "gen_ai.system", "value": {"stringValue": str(details["provider"])}})
        if "input_tokens" in details:
            attrs.append({"key": "gen_ai.usage.input_tokens", "value": {"intValue": str(int(details["input_tokens"]))}})
        if "output_tokens" in details:
            attrs.append({"key": "gen_ai.usage.output_tokens", "value": {"intValue": str(int(details["output_tokens"]))}})
        if self.include_sanitized_prompts and "prompt" in details:
            attrs.append({"key": "gen_ai.prompt", "value": {"stringValue": redact_text(str(details["prompt"]))[:4000]}})

        trace_id = _hex_id(str(event.get("run_id") or event.get("operation_id")), 32)
        span_id = _hex_id(str(event.get("event_id")), 16)
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [{"key": "service.name", "value": {"stringValue": self.service_name}}]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "autofixer.observability"},
                            "spans": [
                                {
                                    "traceId": trace_id,
                                    "spanId": span_id,
                                    "name": f"autofixer.{event.get('stage', 'event')}",
                                    "startTimeUnixNano": now_ns,
                                    "endTimeUnixNano": now_ns,
                                    "attributes": attrs,
                                }
                            ],
                        }
                    ],
                }
            ]
        }

    def emit(self, event: dict[str, Any]) -> None:
        payload = self.build_payload(event)
        if self._http_post is not None:
            self._http_post(self.endpoint, payload, dict(self.headers))
            return
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers=self.headers,
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            if resp.status >= 400:
                raise OSError(f"OTLP HTTP {resp.status}")
