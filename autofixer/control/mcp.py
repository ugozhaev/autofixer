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
        "name": "autofixer_stats",
        "description": "Get execution time, outcome, cost, and token statistics by project, task, model, day, status, and stage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {"type": "string", "enum": ["today", "7d", "30d", "all"]},
                "project_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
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
    {
        "name": "autofixer_list_tracker_tasks",
        "description": "List active/pending board tasks for a project through its configured tracker adapter.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id"],
            "properties": {
                "project_id": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_get_tracker_task",
        "description": "Read full live ticket details, description, status, labels, and comments from the project tracker.",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "task_key"],
            "properties": {
                "project_id": {"type": "string"},
                "task_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_post_tracker_comment",
        "description": "Post a sanitized comment/finding to a tracker ticket and record it in Autofixer dialog history (requires control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "task_key", "text"],
            "properties": {
                "project_id": {"type": "string"},
                "task_key": {"type": "string"},
                "text": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_update_tracker_task",
        "description": "Update a tracker ticket description (replace or append), transition its column, or requeue it in Autofixer (requires control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "task_key"],
            "properties": {
                "project_id": {"type": "string"},
                "task_key": {"type": "string"},
                "description": {"type": "string"},
                "append_description": {"type": "string"},
                "column": {"type": "string"},
                "requeue": {"type": "boolean"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_create_tracker_task",
        "description": "Create a new ticket on a project's tracker board (requires control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "title"],
            "properties": {
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "task_type": {"type": "string"},
                "labels": {"type": "array", "items": {"type": "string"}},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_set_task_queue",
        "description": "Reorder a task in the worker execution queue (top/up/down/bottom/reset) or exclude/re-include it via hold/unhold (requires control scope).",
        "inputSchema": {
            "type": "object",
            "required": ["project_id", "task_key"],
            "properties": {
                "project_id": {"type": "string"},
                "task_key": {"type": "string"},
                "action": {"type": "string", "enum": ["top", "up", "down", "bottom", "reset", "hold", "unhold"]},
                "priority": {"type": "integer", "minimum": -1000, "maximum": 1000},
                "held": {"type": "boolean"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "autofixer_list_models",
        "description": "List available model catalog tiers, defaults, and active global/per-project runtime model overrides.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "autofixer_set_models",
        "description": "Set or reset live runtime model overrides globally or for a specific project (requires control scope).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "worker": {"type": "string"},
                "reviewer": {"type": "string"},
                "fast": {"type": "string"},
                "reset": {"type": "boolean"},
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
        if name == "autofixer_stats":
            return self.service.get_statistics(
                self.auth,
                period=str(args.get("period") or "7d"),
                project_id=str(args["project_id"]) if args.get("project_id") else None,
            )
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
        if name == "autofixer_list_tracker_tasks":
            return self.service.list_tracker_tasks(
                self.auth,
                str(args["project_id"]),
                query=str(args.get("query", "")),
                limit=int(args.get("limit", 50)),
            )
        if name == "autofixer_get_tracker_task":
            return self.service.get_tracker_task(
                self.auth,
                str(args["project_id"]),
                str(args["task_key"]),
            )
        if name == "autofixer_post_tracker_comment":
            return self.service.post_tracker_comment(
                self.auth,
                str(args["project_id"]),
                str(args["task_key"]),
                text=str(args["text"]),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_update_tracker_task":
            return self.service.update_tracker_task(
                self.auth,
                str(args["project_id"]),
                str(args["task_key"]),
                description=str(args["description"]) if "description" in args and args["description"] is not None else None,
                append_description=str(args["append_description"]) if "append_description" in args and args["append_description"] is not None else None,
                column=str(args["column"]) if args.get("column") else None,
                requeue=bool(args.get("requeue", False)),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_create_tracker_task":
            return self.service.create_tracker_task(
                self.auth,
                str(args["project_id"]),
                title=str(args["title"]),
                description=str(args.get("description", "")),
                task_type=str(args.get("task_type", "Task")),
                labels=list(args.get("labels") or []),
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_set_task_queue":
            raw_prio = args.get("priority")
            raw_held = args.get("held")
            return self.service.set_task_queue(
                self.auth,
                str(args["project_id"]),
                str(args["task_key"]),
                action=str(args.get("action", "")),
                priority=int(raw_prio) if raw_prio is not None and not isinstance(raw_prio, bool) else None,
                held=bool(raw_held) if isinstance(raw_held, bool) else None,
                reason=str(args["reason"]) if "reason" in args and args["reason"] is not None else None,
                idempotency_key=args.get("idempotency_key"),
            )
        if name == "autofixer_list_models":
            return self.service.get_models(self.auth)
        if name == "autofixer_set_models":
            return self.service.set_models(
                self.auth,
                project_id=args.get("project_id"),
                worker=args.get("worker"),
                reviewer=args.get("reviewer"),
                fast=args.get("fast"),
                reset=bool(args.get("reset", False)),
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
