"""Thin MCP JSON-RPC 2.0 server exposing ControlService operations as typed tools."""
import json
import sys
from typing import Any, TextIO

from .service import AuthContext, ControlService, ForbiddenError, NotFoundError

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "autofixer_status",
        "description": "Get current autofixer status, configured projects, pending approvals, and daily budgets.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "autofixer_list_projects",
        "description": "List configured multi-repo projects and their policies.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "autofixer_list_runs",
        "description": "List recent autofixer runs filtered by optional project_id and status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "status": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_get_run_diff",
        "description": "Get unified multi-repo diff for a run.",
        "inputSchema": {
            "type": "object",
            "required": ["run_id"],
            "properties": {"run_id": {"type": "string"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_submit_intake",
        "description": "Submit an idea or task intake item (requires intake or control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["text"],
            "properties": {
                "text": {"type": "string"},
                "project_id": {"type": "string"},
                "create_ticket": {"type": "boolean"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_pause",
        "description": "Pause execution globally or for a specific project (requires control scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_resume",
        "description": "Resume execution globally or for a specific project (requires control scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_decide_approval",
        "description": "Approve or reject a pending human-in-the-loop approval (requires control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["approval_id", "decision"],
            "properties": {
                "approval_id": {"type": "string"},
                "decision": {"type": "string", "enum": ["approved", "rejected"]},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
]


class McpServer:
    def __init__(self, service: ControlService, auth: AuthContext):
        self.service = service
        self.auth = auth

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any]:
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "autofixer", "version": "0.1.0"},
                    "capabilities": {"tools": {}},
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                output = self._call_tool(str(name), args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
                        "structuredContent": output,
                        "isError": False,
                    },
                }
            except (ForbiddenError, NotFoundError, ValueError, KeyError) as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"method not found: {method}"},
        }

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "autofixer_status":
            return self.service.get_status(self.auth)
        if name == "autofixer_list_projects":
            return {"projects": self.service.list_projects(self.auth)}
        if name == "autofixer_list_runs":
            return {
                "runs": self.service.list_runs(
                    self.auth,
                    project_id=args.get("project_id"),
                    status=args.get("status"),
                    limit=int(args.get("limit", 50)),
                )
            }
        if name == "autofixer_get_run_diff":
            return self.service.get_run_diff(self.auth, str(args["run_id"]))
        if name == "autofixer_submit_intake":
            return self.service.submit_intake(
                self.auth,
                source="mcp",
                text=str(args["text"]),
                project_id=str(args.get("project_id", "")),
                create_ticket=bool(args.get("create_ticket", False)),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_pause":
            return self.service.pause(
                self.auth,
                project_id=args.get("project_id"),
                reason=str(args.get("reason", "mcp")),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_resume":
            return self.service.resume(
                self.auth,
                project_id=args.get("project_id"),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_decide_approval":
            return self.service.decide_approval(
                self.auth,
                str(args["approval_id"]),
                decision=args["decision"],
                idempotency_key=args.get("idempotency_key"),
            )
        raise ValueError(f"unknown MCP tool: {name}")


def run_stdio_mcp(
    service: ControlService,
    auth: AuthContext,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> None:
    server = McpServer(service, auth)
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        resp = server.handle_request(req)
        out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        out.flush()
