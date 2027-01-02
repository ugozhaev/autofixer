"""Thin HTTP /api/v1/* + OpenAPI 3.1 + SSE Control API and embedded Web UI server."""
import hashlib
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import queue
import secrets
import threading
import time
from typing import Any
import urllib.parse

from ..core.security import redact_text
from ..trackers.base import ConflictError
from .service import AuthContext, ControlService, ForbiddenError, NotFoundError, TokenScope

WEB_DIR = Path(__file__).resolve().parent / "web"
TG_SESSION_COOKIE = "autofixer_tg_session"
DEFAULT_TELEGRAM_SESSION_TTL = 2592000  # 30 days
logger = logging.getLogger("autofixer.control.http")


def _hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _extract_cookie(cookie_header: str | None, name: str) -> str:
    raw = str(cookie_header or "").strip()
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return ""
    morsel = jar.get(name)
    return str(morsel.value).strip() if morsel is not None else ""


def _is_secure_request(headers: Any) -> bool:
    xfp = str(headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    if xfp == "https":
        return True
    fwd = str(headers.get("Forwarded") or "").lower()
    return "proto=https" in fwd


def _build_session_cookie(raw_token: str, *, max_age: int, secure: bool) -> str:
    attrs = [
        f"{TG_SESSION_COOKIE}={raw_token}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
        f"Max-Age={max(0, int(max_age))}",
    ]
    if secure:
        attrs.append("Secure")
    return "; ".join(attrs)


def _check_cookie_csrf(headers: Any, *, allow_empty_content_type: bool = False) -> bool:
    origin = str(headers.get("Origin") or "").strip()
    host = str(headers.get("Host") or "").strip().lower()
    if origin:
        parsed = urllib.parse.urlparse(origin)
        if not parsed.netloc or (host and parsed.netloc.lower() != host):
            return False
    ctype = str(headers.get("Content-Type") or "").strip().lower()
    if ctype:
        if not ctype.startswith("application/json"):
            return False
    elif not allow_empty_content_type:
        return False
    return True


def verify_telegram_init_data(
    init_data: str,
    *,
    bot_token: str,
    allowed_user_ids: set[str],
    max_age_seconds: int = 86400,
    now: float | None = None,
) -> dict[str, str]:
    """Verify Telegram Mini App initData HMAC-SHA256 signature, freshness, and operator allowlist."""
    if not bot_token.strip() or not allowed_user_ids:
        raise ForbiddenError("telegram webapp auth is not configured")
    raw = str(init_data or "").strip()
    if not raw:
        raise ValueError("init_data is required")
    pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
    data = dict(pairs)
    received_hash = str(data.get("hash") or "").strip().lower()
    if not received_hash:
        raise ValueError("missing initData hash")

    check_lines = [f"{k}={v}" for k, v in sorted(pairs, key=lambda kv: kv[0]) if k != "hash"]
    data_check_string = "\n".join(check_lines)
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("invalid initData signature")

    auth_date_raw = str(data.get("auth_date") or "").strip()
    try:
        auth_date = int(auth_date_raw)
    except ValueError as exc:
        raise ValueError("invalid auth_date") from exc
    cur_ts = float(time.time() if now is None else now)
    age = cur_ts - auth_date
    if age > max_age_seconds:
        raise ValueError(f"expired initData auth_date (age={int(age)}s, max={int(max_age_seconds)}s)")
    if auth_date - cur_ts > 300:
        raise ValueError(f"future initData auth_date (skew={int(auth_date - cur_ts)}s)")

    user_raw = str(data.get("user") or "").strip()
    try:
        user_obj = json.loads(user_raw) if user_raw else {}
    except json.JSONDecodeError as exc:
        raise ValueError("invalid user payload") from exc
    if not isinstance(user_obj, dict) or user_obj.get("id") is None:
        raise ValueError("missing user id in initData")
    user_id = str(user_obj["id"]).strip()
    if user_id not in allowed_user_ids:
        raise ForbiddenError("telegram user is not in allowlist")
    return {
        "id": user_id,
        "username": str(user_obj.get("username") or ""),
        "first_name": str(user_obj.get("first_name") or ""),
    }


def build_openapi_spec() -> dict[str, Any]:
    return {
        "openapi": "3.1.0",
        "info": {"title": "Autofixer Control API", "version": "1.0.0"},
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
        "security": [{"bearerAuth": []}],
        "paths": {
            "/api/v1/health": {"get": {"summary": "Health check", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/auth/telegram": {"post": {"summary": "Verify Telegram Mini App initData and issue persistent session token and HttpOnly cookie", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/auth/session": {"get": {"summary": "Validate active Bearer or HttpOnly cookie session", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/auth/logout": {"post": {"summary": "Revoke current persistent session and clear cookie", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/auth/sessions/revoke": {"post": {"summary": "Revoke all or user-scoped persistent Telegram sessions (control scope)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/status": {"get": {"summary": "System status, budgets, and shared service health", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/panel/messages": {
                "get": {"summary": "List panel-wide dialog messages", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Post panel-wide dialog message (chat, note, or analyzer-routed intake)", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/services": {"get": {"summary": "Cached availability of external services across all projects", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/services/check": {"post": {"summary": "Run immediate read-only availability probes for services", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects": {"get": {"summary": "List configured projects with daily usage and last poll", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects/{project_id}": {"get": {"summary": "Get detailed project configuration, usage, repos, and recent events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects/{project_id}/limits": {"post": {"summary": "Set or reset runtime project budget and concurrency limit overrides", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects/{project_id}/autonomy/resume-auto-merge": {"post": {"summary": "Reset a tripped auto-merge circuit breaker for a project", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/models": {
                "get": {"summary": "List catalog model tiers, global defaults, and active runtime model overrides", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Set or reset global runtime model overrides (worker, reviewer, fast)", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/projects/{project_id}/models": {"post": {"summary": "Set or reset per-project runtime model overrides", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects/{project_id}/messages": {
                "get": {"summary": "List project dialog messages", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Post project dialog message (chat, note, or scoped intake)", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/projects/{project_id}/tracker/tasks": {
                "get": {"summary": "List board tasks via project tracker adapter", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Create a new ticket via project tracker adapter", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/tasks": {"get": {"summary": "List aggregated tasks with effective status, counts, filtering, and sorting", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}": {"get": {"summary": "Get task detail with latest run timeline, attempt history, and pending approval", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}/messages": {
                "get": {"summary": "List task dialog messages", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Post task dialog message (chat, note, or note_and_requeue)", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/tasks/{project_id}/{task_key}/sync": {"post": {"summary": "Synchronize live tracker board status for a single task", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}/queue": {"post": {"summary": "Move task in execution queue (top/up/down/bottom/reset), toggle hold, or close task (DONE)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}/tracker": {"get": {"summary": "Read full live ticket details and comments via tracker adapter", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}/tracker/comment": {"post": {"summary": "Post sanitized comment to tracker ticket and sync dialog thread", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/tasks/{project_id}/{task_key}/tracker/update": {"post": {"summary": "Update ticket description/column/requeue via tracker adapter", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/dialog-sessions": {
                "get": {"summary": "List registered interactive dialog sessions and metered spend", "responses": {"200": {"description": "OK"}}},
                "post": {"summary": "Register an interactive dialog session for usage metering", "responses": {"200": {"description": "OK"}}},
            },
            "/api/v1/dialog-sessions/{session_id}/sync": {"post": {"summary": "Incrementally ingest local CLI usage deltas for a dialog session", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/dialog-sessions/{session_id}/close": {"post": {"summary": "Run final usage sync and close a dialog session", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/stats": {"get": {"summary": "Execution time, outcome, cost, and token statistics by project, task, model, day, status, and stage", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/costs": {"get": {"summary": "Backwards-compatible alias for /api/v1/stats (cost, time, and outcome analytics)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/sprints": {"get": {"summary": "Get sprint status for configured projects", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/sprints/refill": {"post": {"summary": "Trigger active sprint refill", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs": {"get": {"summary": "List runs", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}": {"get": {"summary": "Get run details and events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/diff": {"get": {"summary": "Get unified multi-repo diff", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/ui-artifacts/{filename}": {
                "get": {"summary": "Get a validated UI verification screenshot for a run", "responses": {"200": {"description": "Image"}}}
            },
            "/api/v1/runs/{run_id}/merge": {"post": {"summary": "Preflight or operator-confirmed merge of PRs in merge_order", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session": {"get": {"summary": "Get live executor session state and recent redacted events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session/events": {"get": {"summary": "Tail redacted live executor session events after sequence number", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session/pause": {"post": {"summary": "Pause active executor turn without terminating the session", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session/message": {"post": {"summary": "Send an interactive message to a paused executor session", "responses": {"202": {"description": "Accepted"}}}},
            "/api/v1/runs/{run_id}/session/resume": {"post": {"summary": "Resume a paused session back into autonomous workflow (continue or verify_now)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session/close": {"post": {"summary": "Close a paused session and clean up runtime directories", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/session/attach-command": {"post": {"summary": "Build isolated container command for interactive agy TUI attach", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals": {"get": {"summary": "List approvals", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals/{approval_id}/approve": {"post": {"summary": "Approve pending step (supports optional project_id override for intake_routing)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals/{approval_id}/reject": {"post": {"summary": "Reject pending step", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/ideas": {"get": {"summary": "List intake ideas", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/events/recent": {"get": {"summary": "List recent journal events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/intake": {"post": {"summary": "Submit idea or analyzer-routed ticket intake (supports create_ticket, auto_intent, dry_run, task_type, labels)", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/control/poll": {"post": {"summary": "Trigger immediate read-only board poll", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runtime/deploy": {"post": {"summary": "Preflight or execute clean runtime checkout update and restart", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/control/pause": {"post": {"summary": "Pause globally or per project", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/control/resume": {"post": {"summary": "Resume globally or per project", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/quarantine/{project_id}/{task_key}/release": {"post": {"summary": "Release task from quarantine", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/events": {"get": {"summary": "Real-time Server-Sent Events stream", "responses": {"200": {"description": "SSE stream"}}}},
        },
    }


class ControlHttpServer:
    """Zero-dependency threaded HTTP server exposing ControlService + OpenAPI + SSE + Web UI."""

    def __init__(
        self,
        service: ControlService,
        *,
        tokens: dict[str, TokenScope],
        host: str = "127.0.0.1",
        port: int = 8420,
        telegram_bot_token: str = "",
        telegram_allowed_users: set[str] | None = None,
        telegram_session_ttl: int = DEFAULT_TELEGRAM_SESSION_TTL,
        telegram_auth_max_age: int = 86400,
    ):
        self.service = service
        self.tokens = dict(tokens)
        self.host = host
        self.port = port
        self.telegram_bot_token = str(telegram_bot_token or "").strip()
        self.telegram_allowed_users = {str(u).strip() for u in (telegram_allowed_users or set()) if str(u).strip()}
        self.telegram_session_ttl = max(60, int(telegram_session_ttl))
        self.telegram_auth_max_age = max(60, int(telegram_auth_max_age))
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _issue_telegram_session(self, user_id: str) -> tuple[str, float]:
        tok = secrets.token_urlsafe(32)
        now_ts = time.time()
        expires_at = now_ts + self.telegram_session_ttl
        self.service.store.create_web_session(
            token_hash=_hash_session_token(tok),
            user_id=str(user_id).strip(),
            actor=f"tgapp:{str(user_id).strip()}",
            scope="control",
            now_ts=now_ts,
            expires_at=expires_at,
        )
        return tok, expires_at

    def _validate_persisted_telegram_token(
        self,
        raw_token: str,
        *,
        from_cookie: bool,
        now_ts: float | None = None,
    ) -> tuple[AuthContext | None, dict[str, Any] | None]:
        if not raw_token or not self.telegram_bot_token or not self.telegram_allowed_users:
            return None, None
        cur_ts = float(time.time() if now_ts is None else now_ts)
        tok_hash = _hash_session_token(raw_token)
        row = self.service.store.get_active_web_session(tok_hash, now_ts=cur_ts)
        if row is None:
            return None, None
        user_id = str(row.get("user_id") or "").strip()
        if user_id not in self.telegram_allowed_users:
            return None, None
        new_exp = cur_ts + self.telegram_session_ttl
        refreshed = self.service.store.touch_web_session(tok_hash, now_ts=cur_ts, expires_at=new_exp)
        effective_exp = new_exp if refreshed else float(row.get("expires_at") or new_exp)
        scope = str(row.get("scope") or "control")
        if scope not in ("read", "intake", "control"):
            return None, None
        ctx = AuthContext(actor=str(row.get("actor") or f"tgapp:{user_id}"), scope=scope)  # type: ignore[arg-type]
        meta = {
            "token_hash": tok_hash,
            "raw_token": raw_token,
            "user_id": user_id,
            "expires_at": effective_exp,
            "from_cookie": from_cookie,
            "refreshed": refreshed,
        }
        return ctx, meta

    def _authenticate_request(
        self,
        headers: Any,
        *,
        is_mutation: bool = False,
        allow_empty_content_type: bool = False,
    ) -> tuple[AuthContext | None, dict[str, Any] | None, bool]:
        auth_header = str(headers.get("Authorization") or "").strip()
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            scope = self.tokens.get(token)
            if scope is not None:
                return AuthContext(actor=f"http:{scope}", scope=scope), None, False
            ctx, meta = self._validate_persisted_telegram_token(token, from_cookie=False)
            return ctx, meta, False

        cookie_tok = _extract_cookie(headers.get("Cookie"), TG_SESSION_COOKIE)
        if not cookie_tok:
            return None, None, False
        ctx, meta = self._validate_persisted_telegram_token(cookie_tok, from_cookie=True)
        if ctx is None:
            return None, None, False
        if is_mutation and not _check_cookie_csrf(headers, allow_empty_content_type=allow_empty_content_type):
            return None, None, True
        return ctx, meta, False

    def _authenticate(self, auth_header: str | None) -> AuthContext | None:
        ctx, _, _ = self._authenticate_request({"Authorization": auth_header or ""}, is_mutation=False)
        return ctx

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(
                self,
                status: int,
                payload: Any,
                *,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra_headers or ():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _sliding_cookie_headers(self, session_meta: dict[str, Any] | None, *, force: bool = False) -> list[tuple[str, str]]:
                if not session_meta or not session_meta.get("from_cookie"):
                    return []
                if not force and not session_meta.get("refreshed"):
                    return []
                raw_tok = str(session_meta.get("raw_token") or "")
                if not raw_tok:
                    return []
                cookie_val = _build_session_cookie(
                    raw_tok,
                    max_age=outer.telegram_session_ttl,
                    secure=_is_secure_request(self.headers),
                )
                return [("Set-Cookie", cookie_val)]

            def _read_chunked_body(self, max_bytes: int = 262144) -> bytes:
                chunks: list[bytes] = []
                total = 0
                while True:
                    size_line = self.rfile.readline(128)
                    if not size_line:
                        break
                    size_token = size_line.split(b";", 1)[0].strip()
                    if not size_token:
                        continue
                    try:
                        chunk_len = int(size_token, 16)
                    except ValueError as exc:
                        raise ValueError("invalid chunked request body") from exc
                    if chunk_len == 0:
                        # Consume trailing headers / final CRLF
                        while True:
                            trailer = self.rfile.readline(256)
                            if not trailer or trailer in (b"\r\n", b"\n"):
                                break
                        break
                    total += chunk_len
                    if total > max_bytes:
                        raise ValueError("request body too large")
                    chunks.append(self.rfile.read(chunk_len))
                    # Consume trailing CRLF after chunk payload
                    self.rfile.readline(4)
                return b"".join(chunks)

            def _read_json_body(self) -> dict[str, Any]:
                transfer_enc = str(self.headers.get("Transfer-Encoding", "")).lower()
                if "chunked" in transfer_enc:
                    raw = self._read_chunked_body(262144)
                    if not raw:
                        return {}
                else:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0:
                        return {}
                    if length > 262144:
                        raise ValueError("request body too large")
                    raw = self.rfile.read(length)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON object body required")
                return data

            def _serve_web(self, rel_path: str) -> bool:
                name = "index.html" if rel_path in ("", "/") else rel_path.lstrip("/")
                if ".." in name or name.startswith("/"):
                    return False
                target = (WEB_DIR / name).resolve()
                if not target.is_relative_to(WEB_DIR.resolve()) or not target.is_file():
                    return False
                ctype = {
                    ".html": "text/html; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8",
                    ".css": "text/css; charset=utf-8",
                }.get(target.suffix, "application/octet-stream")
                data = target.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return True

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                qs = urllib.parse.parse_qs(parsed.query)

                if path == "/api/v1/health":
                    self._send_json(200, {"status": "ok"})
                    return
                if path == "/openapi.json":
                    self._send_json(200, build_openapi_spec())
                    return
                if not path.startswith("/api/"):
                    if self._serve_web(path):
                        return
                    self._send_json(404, {"error": "not_found"})
                    return

                auth, session_meta, _ = outer._authenticate_request(self.headers, is_mutation=False)
                if auth is None:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if path == "/api/v1/auth/session":
                    payload: dict[str, Any] = {
                        "authenticated": True,
                        "actor": auth.actor,
                        "scope": auth.scope,
                    }
                    if session_meta is not None:
                        payload["user_id"] = session_meta["user_id"]
                        payload["expires_at"] = int(session_meta["expires_at"])
                    self._send_json(
                        200,
                        payload,
                        extra_headers=self._sliding_cookie_headers(session_meta, force=True),
                    )
                    return
                cookie_hdrs = self._sliding_cookie_headers(session_meta)
                try:
                    if path == "/api/v1/status":
                        self._send_json(200, outer.service.get_status(auth), extra_headers=cookie_hdrs)
                    elif path == "/api/v1/services":
                        self._send_json(200, outer.service.get_services(auth))
                    elif path == "/api/v1/projects":
                        self._send_json(200, {"projects": outer.service.list_projects(auth)})
                    elif path.startswith("/api/v1/projects/") and path.endswith("/tracker/tasks"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/tracker/tasks")])
                        self._send_json(
                            200,
                            outer.service.list_tracker_tasks(
                                auth,
                                project_id,
                                query=qs.get("q", [""])[0],
                                limit=int(qs.get("limit", ["50"])[0]),
                            ),
                        )
                    elif path.startswith("/api/v1/projects/") and path.endswith("/messages"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/messages")])
                        self._send_json(
                            200,
                            {
                                "messages": outer.service.list_project_messages(
                                    auth, project_id, limit=int(qs.get("limit", ["100"])[0])
                                )
                            },
                        )
                    elif path.startswith("/api/v1/projects/"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") :])
                        self._send_json(200, outer.service.get_project_detail(auth, project_id))
                    elif path == "/api/v1/panel/messages":
                        self._send_json(
                            200,
                            {
                                "messages": outer.service.list_panel_messages(
                                    auth, limit=int(qs.get("limit", ["100"])[0])
                                )
                            },
                        )
                    elif path == "/api/v1/dialog-sessions":
                        self._send_json(
                            200,
                            {
                                "sessions": outer.service.list_dialog_sessions(
                                    auth,
                                    project_id=qs.get("project_id", [None])[0],
                                    task_key=qs.get("task_key", [None])[0],
                                    status=qs.get("status", [None])[0],
                                    limit=int(qs.get("limit", ["100"])[0]),
                                )
                            },
                        )
                    elif path == "/api/v1/tasks":
                        inc_arch = qs.get("include_archived", [""])[0].strip().lower() in ("1", "true", "yes")
                        self._send_json(
                            200,
                            outer.service.list_tasks(
                                auth,
                                project_id=qs.get("project_id", [None])[0],
                                status_group=qs.get("status_group", [None])[0],
                                status=qs.get("status", [None])[0],
                                work_type=qs.get("work_type", [None])[0],
                                query=qs.get("q", [None])[0],
                                sort=qs.get("sort", ["attention"])[0],
                                limit=int(qs.get("limit", ["100"])[0]),
                                include_archived=inc_arch,
                            ),
                        )
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/tracker"):
                        rest = path[len("/api/v1/tasks/") : -len("/tracker")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        self._send_json(
                            200,
                            outer.service.get_tracker_task(
                                auth,
                                urllib.parse.unquote(raw_pid),
                                urllib.parse.unquote(raw_tk),
                            ),
                        )
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/messages"):
                        rest = path[len("/api/v1/tasks/") : -len("/messages")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        self._send_json(
                            200,
                            {
                                "messages": outer.service.list_task_messages(
                                    auth,
                                    urllib.parse.unquote(raw_pid),
                                    urllib.parse.unquote(raw_tk),
                                    limit=int(qs.get("limit", ["100"])[0]),
                                )
                            },
                        )
                    elif path.startswith("/api/v1/tasks/"):
                        rest = path[len("/api/v1/tasks/") :]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        self._send_json(
                            200,
                            outer.service.get_task_detail(
                                auth,
                                urllib.parse.unquote(raw_pid),
                                urllib.parse.unquote(raw_tk),
                            ),
                        )
                    elif path in ("/api/v1/stats", "/api/v1/costs"):
                        self._send_json(
                            200,
                            outer.service.get_statistics(
                                auth,
                                period=qs.get("period", ["7d"])[0],
                                project_id=qs.get("project_id", [None])[0],
                                include_zero_cost_runs=(path == "/api/v1/stats"),
                            ),
                        )
                    elif path == "/api/v1/models":
                        self._send_json(200, outer.service.get_models(auth))
                    elif path == "/api/v1/sprints":
                        self._send_json(
                            200,
                            outer.service.get_sprint_status(auth, project_id=qs.get("project_id", [""])[0]),
                        )
                    elif path == "/api/v1/runs":
                        self._send_json(
                            200,
                            {
                                "runs": outer.service.list_runs(
                                    auth,
                                    project_id=qs.get("project_id", [None])[0],
                                    status=qs.get("status", [None])[0],
                                    limit=int(qs.get("limit", ["50"])[0]),
                                )
                            },
                        )
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/events"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/events")])
                        self._send_json(
                            200,
                            outer.service.list_live_session_events(
                                auth,
                                run_id,
                                after_seq=int(qs.get("after_seq", ["0"])[0]),
                                limit=int(qs.get("limit", ["200"])[0]),
                            ),
                        )
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session")])
                        self._send_json(200, outer.service.get_live_session(auth, run_id))
                    elif path.startswith("/api/v1/runs/") and "/ui-artifacts/" in path:
                        rest = path[len("/api/v1/runs/") :]
                        raw_rid, raw_fname = rest.split("/ui-artifacts/", 1)
                        run_id = urllib.parse.unquote(raw_rid)
                        fname = urllib.parse.unquote(raw_fname)
                        data, ctype = outer.service.get_run_ui_artifact(auth, run_id, fname)
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Cache-Control", "private, max-age=300")
                        self.send_header("X-Content-Type-Options", "nosniff")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/diff"):
                        run_id = path[len("/api/v1/runs/") : -len("/diff")]
                        self._send_json(200, outer.service.get_run_diff(auth, run_id))
                    elif path.startswith("/api/v1/runs/"):
                        run_id = path[len("/api/v1/runs/") :]
                        self._send_json(200, outer.service.get_run(auth, run_id))
                    elif path == "/api/v1/approvals":
                        st = qs.get("status", ["pending"])[0]
                        self._send_json(200, {"approvals": outer.service.list_approvals(auth, status=st or None)})
                    elif path == "/api/v1/ideas":
                        self._send_json(200, {"ideas": outer.service.list_ideas(auth)})
                    elif path == "/api/v1/events/recent":
                        self._send_json(
                            200,
                            {
                                "events": outer.service.list_events(
                                    auth,
                                    project_id=qs.get("project_id", [None])[0],
                                    limit=int(qs.get("limit", ["50"])[0]),
                                )
                            },
                        )
                    elif path == "/api/v1/events":
                        max_events = int(qs.get("max_events", ["0"])[0])
                        self._stream_sse(auth, max_events=max_events)
                    else:
                        self._send_json(404, {"error": "not_found"})
                except ForbiddenError as exc:
                    self._send_json(403, {"error": "forbidden", "detail": str(exc)})
                except NotFoundError as exc:
                    self._send_json(404, {"error": "not_found", "detail": str(exc)})
                except ConflictError as exc:
                    self._send_json(409, {"error": "conflict", "detail": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": "bad_request", "detail": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": "internal_error", "detail": redact_text(str(exc))[:300]})

            def _stream_sse(self, auth: AuthContext, *, max_events: int = 0) -> None:
                outer.service._require_scope(auth, "read")
                sub, unsub = outer.service.journal.subscribe()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                sent = 0
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            event = sub.get(timeout=0.5)
                        except queue.Empty:
                            if max_events > 0:
                                break
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            continue
                        line = f"event: {event['stage']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(line)
                        self.wfile.flush()
                        sent += 1
                        if max_events > 0 and sent >= max_events:
                            break
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    unsub()

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path == "/api/v1/auth/telegram":
                    try:
                        body = self._read_json_body()
                        user = verify_telegram_init_data(
                            str(body.get("init_data", "")),
                            bot_token=outer.telegram_bot_token,
                            allowed_user_ids=outer.telegram_allowed_users,
                            max_age_seconds=outer.telegram_auth_max_age,
                        )
                        tok, exp = outer._issue_telegram_session(user["id"])
                        cookie_val = _build_session_cookie(
                            tok,
                            max_age=outer.telegram_session_ttl,
                            secure=_is_secure_request(self.headers),
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "token": tok,
                                "scope": "control",
                                "expires_at": int(exp),
                                "user": user,
                            },
                            extra_headers=[("Set-Cookie", cookie_val)],
                        )
                    except ForbiddenError as exc:
                        logger.warning("Telegram WebApp auth forbidden (403): %s", redact_text(str(exc))[:200])
                        self._send_json(403, {"error": "forbidden", "detail": str(exc)})
                    except ValueError as exc:
                        logger.warning("Telegram WebApp auth rejected (401): %s", redact_text(str(exc))[:200])
                        self._send_json(401, {"error": "unauthorized", "detail": str(exc)})
                    except Exception as exc:
                        logger.warning("Telegram WebApp auth error (500): %s", type(exc).__name__)
                        self._send_json(500, {"error": "internal_error", "detail": redact_text(str(exc))[:300]})
                    return
                if path == "/api/v1/auth/logout":
                    auth, session_meta, csrf_failed = outer._authenticate_request(
                        self.headers,
                        is_mutation=True,
                        allow_empty_content_type=True,
                    )
                    if csrf_failed:
                        self.close_connection = True
                        self._send_json(
                            403,
                            {"error": "forbidden", "detail": "cross-site cookie mutation rejected"},
                            extra_headers=[("Connection", "close")],
                        )
                        return
                    if auth is None:
                        self.close_connection = True
                        self._send_json(401, {"error": "unauthorized"}, extra_headers=[("Connection", "close")])
                        return
                    try:
                        self._read_json_body()
                    except Exception:
                        self.close_connection = True
                    revoked = 0
                    if session_meta is not None:
                        revoked = outer.service.store.revoke_web_session(
                            str(session_meta["token_hash"]),
                            now_ts=time.time(),
                        )
                    clear_cookie = _build_session_cookie(
                        "",
                        max_age=0,
                        secure=_is_secure_request(self.headers),
                    )
                    hdrs = [("Set-Cookie", clear_cookie)]
                    if self.close_connection:
                        hdrs.append(("Connection", "close"))
                    self._send_json(
                        200,
                        {"ok": True, "revoked": revoked > 0},
                        extra_headers=hdrs,
                    )
                    return
                auth, session_meta, csrf_failed = outer._authenticate_request(self.headers, is_mutation=True)
                if csrf_failed:
                    self.close_connection = True
                    self._send_json(
                        403,
                        {"error": "forbidden", "detail": "cross-site cookie mutation rejected"},
                        extra_headers=[("Connection", "close")],
                    )
                    return
                if auth is None:
                    self.close_connection = True
                    self._send_json(401, {"error": "unauthorized"}, extra_headers=[("Connection", "close")])
                    return
                if path == "/api/v1/auth/sessions/revoke":
                    try:
                        outer.service._require_scope(auth, "control")
                        body = self._read_json_body()
                        target_uid = str(body.get("user_id") or "").strip() or None
                        revoked_count = outer.service.store.revoke_web_sessions(
                            user_id=target_uid,
                            now_ts=time.time(),
                        )
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "revoked_count": revoked_count,
                                "user_id": target_uid or "",
                            },
                        )
                    except ForbiddenError as exc:
                        self.close_connection = True
                        self._send_json(
                            403,
                            {"error": "forbidden", "detail": str(exc)},
                            extra_headers=[("Connection", "close")],
                        )
                    except ValueError as exc:
                        self._send_json(400, {"error": "bad_request", "detail": str(exc)})
                    except Exception as exc:
                        self._send_json(500, {"error": "internal_error", "detail": redact_text(str(exc))[:300]})
                    return
                idem = self.headers.get("Idempotency-Key")
                try:
                    body = self._read_json_body()
                    if path == "/api/v1/control/poll":
                        res = outer.service.trigger_poll(auth, idempotency_key=idem)
                        self._send_json(200, res)
                    elif path == "/api/v1/services/check":
                        res = outer.service.check_services(
                            auth,
                            project_id=str(body["project_id"]) if body.get("project_id") else None,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/control/pause":
                        res = outer.service.pause(
                            auth,
                            project_id=body.get("project_id"),
                            reason=str(body.get("reason", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/control/resume":
                        res = outer.service.resume(auth, project_id=body.get("project_id"), idempotency_key=idem)
                        self._send_json(200, res)
                    elif path == "/api/v1/models":
                        res = outer.service.set_models(
                            auth,
                            worker=body.get("worker"),
                            reviewer=body.get("reviewer"),
                            fast=body.get("fast"),
                            reset=bool(body.get("reset", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/projects/") and path.endswith("/models"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/models")])
                        res = outer.service.set_models(
                            auth,
                            project_id=project_id,
                            worker=body.get("worker"),
                            reviewer=body.get("reviewer"),
                            fast=body.get("fast"),
                            reset=bool(body.get("reset", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/projects/") and path.endswith("/limits"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/limits")])
                        res = outer.service.update_project_limits(
                            auth,
                            project_id,
                            limits={k: v for k, v in body.items() if k != "reset"} if not body.get("reset") else None,
                            reset=bool(body.get("reset", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/projects/") and path.endswith("/autonomy/resume-auto-merge"):
                        project_id = urllib.parse.unquote(
                            path[len("/api/v1/projects/") : -len("/autonomy/resume-auto-merge")]
                        )
                        res = outer.service.resume_project_auto_merge(
                            auth,
                            project_id,
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/projects/") and path.endswith("/tracker/tasks"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/tracker/tasks")])
                        raw_labels = body.get("labels")
                        labels_list = [str(x) for x in raw_labels] if isinstance(raw_labels, list) else []
                        res = outer.service.create_tracker_task(
                            auth,
                            project_id,
                            title=str(body.get("title", "")),
                            description=str(body.get("description", "")),
                            task_type=str(body.get("task_type", "Task")),
                            labels=labels_list,
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/projects/") and path.endswith("/messages"):
                        project_id = urllib.parse.unquote(path[len("/api/v1/projects/") : -len("/messages")])
                        res = outer.service.post_project_message(
                            auth,
                            project_id,
                            text=str(body.get("text", "")),
                            mode=str(body.get("mode", "note")),
                            create_ticket=bool(body.get("create_ticket", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/panel/messages":
                        res = outer.service.post_panel_message(
                            auth,
                            text=str(body.get("text", "")),
                            mode=str(body.get("mode", "note")),
                            create_ticket=bool(body.get("create_ticket", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/dialog-sessions":
                        res = outer.service.register_dialog_session(
                            auth,
                            project_id=str(body.get("project_id", "")),
                            task_key=str(body.get("task_key", "")),
                            agent_key=str(body.get("agent_key", "shell")),
                            terminal_id=str(body.get("terminal_id", "")),
                            session_id=str(body["session_id"]) if body.get("session_id") else None,
                            scope=str(body.get("scope", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/dialog-sessions/") and path.endswith("/sync"):
                        sid = urllib.parse.unquote(path[len("/api/v1/dialog-sessions/") : -len("/sync")])
                        res = outer.service.sync_dialog_session(
                            auth,
                            sid,
                            terminal_id=str(body["terminal_id"]) if body.get("terminal_id") else None,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/dialog-sessions/") and path.endswith("/close"):
                        sid = urllib.parse.unquote(path[len("/api/v1/dialog-sessions/") : -len("/close")])
                        res = outer.service.close_dialog_session(auth, sid)
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/tracker/comment"):
                        rest = path[len("/api/v1/tasks/") : -len("/tracker/comment")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        res = outer.service.post_tracker_comment(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            text=str(body.get("text", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/tracker/update"):
                        rest = path[len("/api/v1/tasks/") : -len("/tracker/update")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        res = outer.service.update_tracker_task(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            description=str(body["description"]) if "description" in body and body["description"] is not None else None,
                            append_description=str(body["append_description"]) if "append_description" in body and body["append_description"] is not None else None,
                            column=str(body["column"]) if body.get("column") else None,
                            requeue=bool(body.get("requeue", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/messages"):
                        rest = path[len("/api/v1/tasks/") : -len("/messages")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        res = outer.service.post_task_message(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            text=str(body.get("text", "")),
                            mode=str(body.get("mode", "note")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/unblock"):
                        rest = path[len("/api/v1/tasks/") : -len("/unblock")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        res = outer.service.unblock_task(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/sync"):
                        rest = path[len("/api/v1/tasks/") : -len("/sync")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        res = outer.service.sync_task_status(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/tasks/") and path.endswith("/queue"):
                        rest = path[len("/api/v1/tasks/") : -len("/queue")]
                        if "/" not in rest:
                            self._send_json(404, {"error": "not_found"})
                            return
                        raw_pid, raw_tk = rest.split("/", 1)
                        raw_prio = body.get("priority")
                        raw_held = body.get("held")
                        res = outer.service.set_task_queue(
                            auth,
                            urllib.parse.unquote(raw_pid),
                            urllib.parse.unquote(raw_tk),
                            action=str(body.get("action", "")),
                            priority=int(raw_prio) if raw_prio is not None and not isinstance(raw_prio, bool) else None,
                            held=bool(raw_held) if isinstance(raw_held, bool) else None,
                            reason=str(body["reason"]) if "reason" in body and body["reason"] is not None else None,
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/sprints/refill":
                        res = outer.service.refill_sprint(
                            auth,
                            project_id=str(body.get("project_id", "")),
                            dry_run=bool(body.get("dry_run", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/runtime/deploy":
                        res = outer.service.deploy_runtime(
                            auth,
                            dry_run=bool(body.get("dry_run", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path == "/api/v1/intake":
                        raw_labels = body.get("labels")
                        labels_tuple = (
                            tuple(str(x).strip() for x in raw_labels if str(x).strip())
                            if isinstance(raw_labels, list)
                            else ()
                        )
                        res = outer.service.submit_intake(
                            auth,
                            source=str(body.get("source", "api")),
                            text=str(body.get("text", "")),
                            project_id=str(body.get("project_id", "")),
                            create_ticket=bool(body.get("create_ticket", False)),
                            auto_intent=bool(body.get("auto_intent", False)),
                            dry_run=bool(body.get("dry_run", False)),
                            labels=labels_tuple,
                            task_type=str(body.get("task_type", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/pause"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/pause")])
                        res = outer.service.pause_live_session(auth, run_id, idempotency_key=idem)
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/message"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/message")])
                        res = outer.service.send_live_session_message(
                            auth,
                            run_id,
                            text=str(body.get("text", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(202, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/resume"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/resume")])
                        res = outer.service.resume_live_session(
                            auth,
                            run_id,
                            mode=str(body.get("mode", "continue")),
                            prompt=str(body.get("prompt", "")),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/close"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/close")])
                        res = outer.service.close_live_session(
                            auth,
                            run_id,
                            requeue=bool(body.get("requeue", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/session/attach-command"):
                        run_id = urllib.parse.unquote(path[len("/api/v1/runs/") : -len("/session/attach-command")])
                        res = outer.service.get_live_session_attach_command(auth, run_id)
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/runs/") and path.endswith("/merge"):
                        run_id = path[len("/api/v1/runs/") : -len("/merge")]
                        res = outer.service.merge_run_prs(
                            auth,
                            run_id,
                            confirm=bool(body.get("confirm", False)),
                            idempotency_key=idem,
                        )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/approvals/") and (
                        path.endswith("/approve") or path.endswith("/reject")
                    ):
                        if path.endswith("/approve"):
                            approval_id = path[len("/api/v1/approvals/") : -len("/approve")]
                            res = outer.service.decide_approval(
                                auth,
                                approval_id,
                                decision="approved",
                                project_id=str(body.get("project_id", "")),
                                idempotency_key=idem,
                            )
                        else:
                            approval_id = path[len("/api/v1/approvals/") : -len("/reject")]
                            res = outer.service.decide_approval(
                                auth, approval_id, decision="rejected", idempotency_key=idem
                            )
                        self._send_json(200, res)
                    elif path.startswith("/api/v1/quarantine/") and path.endswith("/release"):
                        rest = path[len("/api/v1/quarantine/") : -len("/release")]
                        project_id, task_key = rest.split("/", 1)
                        res = outer.service.release_quarantine(auth, project_id, task_key, idempotency_key=idem)
                        self._send_json(200, res)
                    else:
                        self._send_json(404, {"error": "not_found"})
                except ForbiddenError as exc:
                    self._send_json(403, {"error": "forbidden", "detail": str(exc)})
                except NotFoundError as exc:
                    self._send_json(404, {"error": "not_found", "detail": str(exc)})
                except ConflictError as exc:
                    self._send_json(409, {"error": "conflict", "detail": str(exc)})
                except ValueError as exc:
                    self._send_json(400, {"error": "bad_request", "detail": str(exc)})
                except Exception as exc:
                    self._send_json(500, {"error": "internal_error", "detail": redact_text(str(exc))[:300]})

        return Handler

    def start_background(self) -> tuple[str, int]:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        bound_host, bound_port = self._httpd.server_address[:2]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return str(bound_host), int(bound_port)

    def serve_forever(self) -> None:
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        try:
            self._httpd.serve_forever()
        finally:
            self._httpd.server_close()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
