"""Thin HTTP /api/v1/* + OpenAPI 3.1 + SSE Control API and embedded Web UI server."""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import queue
import threading
from typing import Any
import urllib.parse

from .service import AuthContext, ControlService, ForbiddenError, NotFoundError, TokenScope

WEB_DIR = Path(__file__).resolve().parent / "web"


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
            "/api/v1/status": {"get": {"summary": "System status and budgets", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/projects": {"get": {"summary": "List configured projects", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs": {"get": {"summary": "List runs", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}": {"get": {"summary": "Get run details and events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/diff": {"get": {"summary": "Get unified multi-repo diff", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/runs/{run_id}/merge": {"post": {"summary": "Preflight or operator-confirmed merge of PRs in merge_order", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals": {"get": {"summary": "List approvals", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals/{approval_id}/approve": {"post": {"summary": "Approve pending step", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/approvals/{approval_id}/reject": {"post": {"summary": "Reject pending step", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/ideas": {"get": {"summary": "List intake ideas", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/events/recent": {"get": {"summary": "List recent journal events", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/intake": {"post": {"summary": "Submit idea or task intake", "responses": {"200": {"description": "OK"}}}},
            "/api/v1/control/poll": {"post": {"summary": "Trigger immediate read-only board poll", "responses": {"200": {"description": "OK"}}}},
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
    ):
        self.service = service
        self.tokens = dict(tokens)
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _authenticate(self, auth_header: str | None) -> AuthContext | None:
        if not auth_header or not auth_header.startswith("Bearer "):
            return None
        token = auth_header[7:].strip()
        scope = self.tokens.get(token)
        if scope is None:
            return None
        return AuthContext(actor=f"http:{scope}", scope=scope)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json_body(self) -> dict[str, Any]:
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

                auth = outer._authenticate(self.headers.get("Authorization"))
                if auth is None:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                try:
                    if path == "/api/v1/status":
                        self._send_json(200, outer.service.get_status(auth))
                    elif path == "/api/v1/projects":
                        self._send_json(200, {"projects": outer.service.list_projects(auth)})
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
                except ValueError as exc:
                    self._send_json(400, {"error": "bad_request", "detail": str(exc)})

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
                auth = outer._authenticate(self.headers.get("Authorization"))
                if auth is None:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                idem = self.headers.get("Idempotency-Key")
                try:
                    body = self._read_json_body()
                    if path == "/api/v1/control/poll":
                        res = outer.service.trigger_poll(auth, idempotency_key=idem)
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
                    elif path == "/api/v1/intake":
                        res = outer.service.submit_intake(
                            auth,
                            source=str(body.get("source", "api")),
                            text=str(body.get("text", "")),
                            project_id=str(body.get("project_id", "")),
                            create_ticket=bool(body.get("create_ticket", False)),
                            idempotency_key=idem,
                        )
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
                                auth, approval_id, decision="approved", idempotency_key=idem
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
                except ValueError as exc:
                    self._send_json(400, {"error": "bad_request", "detail": str(exc)})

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
