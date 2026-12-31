"""Strictly read-only Telegram MTProto Streamable HTTP MCP server with chat allowlist and redaction."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import tomllib
from typing import Any, Protocol
import uuid

from ..core.security import redact_text


@dataclass(frozen=True)
class AllowedTelegramChat:
    chat_id: str
    label: str = ""
    description: str = ""


@dataclass(frozen=True)
class TelegramMcpConfig:
    host: str = "127.0.0.1"
    port: int = 8425
    token_env: str = "AUTOFIXER_TG_MCP_TOKEN"
    api_id_env: str = "AUTOFIXER_TG_API_ID"
    api_hash_env: str = "AUTOFIXER_TG_API_HASH"
    session_path: Path = Path("~/.local/state/autofixer/telegram-mcp.session")
    allowed_chats: tuple[AllowedTelegramChat, ...] = ()


@dataclass(frozen=True)
class ChatMessageRecord:
    chat_id: str
    message_id: int
    date: str
    sender: str
    text: str
    reply_to_message_id: int | None = None
    has_media: bool = False
    media_type: str = ""

    def to_sanitized_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "chat_id": str(self.chat_id),
            "message_id": int(self.message_id),
            "date": str(self.date),
            "sender": redact_text(str(self.sender or "")),
            "text": redact_text(str(self.text or "")),
        }
        if self.reply_to_message_id is not None and self.reply_to_message_id > 0:
            out["reply_to_message_id"] = int(self.reply_to_message_id)
        if self.has_media:
            out["has_media"] = True
            if self.media_type:
                out["media_type"] = str(self.media_type)
        return out


class TelegramReaderBackend(Protocol):
    """Read-only Telegram chat reader backend (implemented by Telethon or test fakes)."""

    def get_messages(self, chat_id: str, message_ids: list[int]) -> list[ChatMessageRecord]: ...

    def get_replies(self, chat_id: str, root_message_id: int, *, limit: int = 80) -> list[ChatMessageRecord]: ...

    def get_context_around(
        self,
        chat_id: str,
        message_id: int,
        *,
        before: int = 15,
        after: int = 30,
    ) -> list[ChatMessageRecord]: ...

    def search_chat(
        self,
        chat_id: str,
        query: str,
        *,
        limit: int = 30,
        min_id: int = 0,
        max_id: int = 0,
    ) -> list[ChatMessageRecord]: ...

    def close(self) -> None: ...


def load_telegram_mcp_config(path: Path) -> TelegramMcpConfig:
    target = Path(path).expanduser()
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"telegram MCP config file required (no symlinks): {target}")
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    if raw.get("schema_version", 1) != 1:
        raise ValueError("unsupported telegram MCP config schema_version")
    srv = raw.get("server", {})
    tg = raw.get("telegram", {})
    chats_raw = raw.get("allowed_chats", [])
    if not isinstance(chats_raw, list) or not chats_raw:
        raise ValueError("telegram MCP config must define at least one [[allowed_chats]] entry")
    allowed: list[AllowedTelegramChat] = []
    seen: set[str] = set()
    for item in chats_raw:
        if not isinstance(item, dict):
            raise ValueError("each [[allowed_chats]] entry must be a table")
        cid = str(item.get("chat_id", "")).strip()
        if not cid:
            raise ValueError("allowed_chats.chat_id must be non-empty")
        if cid in seen:
            raise ValueError(f"duplicate allowed_chats.chat_id: {cid!r}")
        seen.add(cid)
        allowed.append(
            AllowedTelegramChat(
                chat_id=cid,
                label=str(item.get("label", "")).strip(),
                description=str(item.get("description", "")).strip(),
            )
        )
    port = int(srv.get("port", 8425))
    if not (1 <= port <= 65535):
        raise ValueError(f"invalid server.port: {port}")
    return TelegramMcpConfig(
        host=str(srv.get("host", "127.0.0.1")).strip() or "127.0.0.1",
        port=port,
        token_env=str(srv.get("token_env", "AUTOFIXER_TG_MCP_TOKEN")).strip() or "AUTOFIXER_TG_MCP_TOKEN",
        api_id_env=str(tg.get("api_id_env", "AUTOFIXER_TG_API_ID")).strip() or "AUTOFIXER_TG_API_ID",
        api_hash_env=str(tg.get("api_hash_env", "AUTOFIXER_TG_API_HASH")).strip() or "AUTOFIXER_TG_API_HASH",
        session_path=Path(str(tg.get("session_path", "~/.local/state/autofixer/telegram-mcp.session"))).expanduser(),
        allowed_chats=tuple(allowed),
    )


_RO_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TELEGRAM_MCP_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "tg_list_allowed_chats",
        "description": "List Telegram chats explicitly allowed by operator policy (chat_id, label, description).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
        "annotations": _RO_ANNOTATIONS,
    },
    {
        "name": "tg_get_messages",
        "description": "Fetch specific Telegram messages by numeric message IDs from an allowed chat (read-only, sanitized).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["chat_id", "message_ids"],
            "properties": {
                "chat_id": {"type": "string", "description": "Allowlisted chat_id (e.g. '-1001234567890') or exact label."},
                "message_ids": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 1},
                    "minItems": 1,
                    "maxItems": 50,
                    "description": "Numeric Telegram message IDs to fetch.",
                },
            },
        },
        "annotations": _RO_ANNOTATIONS,
    },
    {
        "name": "tg_get_thread",
        "description": (
            "Reconstruct a full Telegram reply chain (walking UP to root via reply_to_message_id and DOWN across replies) "
            "starting from message_id in an allowed chat."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["chat_id", "message_id"],
            "properties": {
                "chat_id": {"type": "string", "description": "Allowlisted chat_id or exact label."},
                "message_id": {"type": "integer", "minimum": 1},
                "max_depth": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25},
                "max_replies": {"type": "integer", "minimum": 1, "maximum": 150, "default": 80},
            },
        },
        "annotations": _RO_ANNOTATIONS,
    },
    {
        "name": "tg_get_context_around",
        "description": (
            "Read surrounding messages immediately before and after message_id in an allowed chat "
            "(useful when participants respond without using formal reply links)."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["chat_id", "message_id"],
            "properties": {
                "chat_id": {"type": "string", "description": "Allowlisted chat_id or exact label."},
                "message_id": {"type": "integer", "minimum": 1},
                "before": {"type": "integer", "minimum": 0, "maximum": 50, "default": 15},
                "after": {"type": "integer", "minimum": 0, "maximum": 100, "default": 30},
            },
        },
        "annotations": _RO_ANNOTATIONS,
    },
    {
        "name": "tg_search_chat",
        "description": "Search messages by text query inside an allowed Telegram chat (read-only, sanitized).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["chat_id", "query"],
            "properties": {
                "chat_id": {"type": "string", "description": "Allowlisted chat_id or exact label."},
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
                "min_id": {"type": "integer", "minimum": 0, "default": 0},
                "max_id": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
        "annotations": _RO_ANNOTATIONS,
    },
)


class TelegramMcpService:
    """Enforces strict allowlist, read-only tool semantics, thread walking, and redaction."""

    def __init__(self, allowed_chats: tuple[AllowedTelegramChat, ...], backend: TelegramReaderBackend):
        if not allowed_chats:
            raise ValueError("allowed_chats must not be empty")
        self._allowed = tuple(allowed_chats)
        self._by_id = {c.chat_id: c for c in self._allowed}
        self._by_label = {c.label.lower(): c for c in self._allowed if c.label}
        self._backend = backend

    def resolve_allowed_chat(self, raw_chat_id: Any) -> AllowedTelegramChat:
        key = str(raw_chat_id or "").strip()
        if not key:
            raise PermissionError("chat_id is required and must be in allowed_chats")
        if key in self._by_id:
            return self._by_id[key]
        if key.lower() in self._by_label:
            return self._by_label[key.lower()]
        raise PermissionError(f"chat_id {key!r} is not in allowed_chats allowlist")

    def list_tools(self) -> list[dict[str, Any]]:
        return list(TELEGRAM_MCP_TOOLS)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "tg_list_allowed_chats":
            return {
                "chats": [
                    {
                        "chat_id": c.chat_id,
                        "label": redact_text(c.label),
                        "description": redact_text(c.description),
                    }
                    for c in self._allowed
                ]
            }

        if name == "tg_get_messages":
            chat = self.resolve_allowed_chat(args.get("chat_id"))
            raw_ids = args.get("message_ids")
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ValueError("message_ids must be a non-empty list of positive integers")
            if len(raw_ids) > 50:
                raise ValueError("message_ids accepts at most 50 IDs per call")
            mids: list[int] = []
            seen: set[int] = set()
            for item in raw_ids:
                if type(item) is not int or item <= 0:
                    raise ValueError(f"invalid message_id: {item!r}")
                if item not in seen:
                    seen.add(item)
                    mids.append(item)
            recs = self._backend.get_messages(chat.chat_id, mids)
            by_id = {r.message_id: r for r in recs}
            found = [by_id[m].to_sanitized_dict() for m in sorted(by_id)]
            missing = [m for m in mids if m not in by_id]
            return {
                "chat_id": chat.chat_id,
                "label": redact_text(chat.label),
                "messages": found,
                "missing_ids": missing,
            }

        if name == "tg_get_thread":
            chat = self.resolve_allowed_chat(args.get("chat_id"))
            mid = args.get("message_id")
            if type(mid) is not int or mid <= 0:
                raise ValueError("message_id must be a positive integer")
            max_depth = min(max(int(args.get("max_depth", 25)), 1), 50)
            max_replies = min(max(int(args.get("max_replies", 80)), 1), 150)

            collected: dict[int, ChatMessageRecord] = {}
            cur_id = mid
            root_id = mid
            # Walk UP via reply_to_message_id until root or max_depth
            for _ in range(max_depth):
                if cur_id in collected:
                    rec = collected[cur_id]
                else:
                    batch = self._backend.get_messages(chat.chat_id, [cur_id])
                    if not batch:
                        break
                    rec = batch[0]
                    collected[rec.message_id] = rec
                root_id = rec.message_id
                parent_id = rec.reply_to_message_id
                if not parent_id or parent_id <= 0 or parent_id in collected:
                    break
                cur_id = parent_id

            # Collect direct replies to both root_id and target mid (handles Telegram reply chains & nested quotes)
            seed_targets = [root_id] if root_id == mid else [root_id, mid]
            for target_id in seed_targets:
                for rep in self._backend.get_replies(chat.chat_id, target_id, limit=max_replies):
                    collected[rep.message_id] = rep

            # Scan a modest forward window after root_id to capture nested replies-to-replies in flat groups
            window_msgs = self._backend.get_context_around(
                chat.chat_id,
                root_id,
                before=0,
                after=min(max_replies, 100),
            )
            by_win = {m.message_id: m for m in window_msgs}
            # Iteratively add any message in the window replying to a message already in the thread
            changed = True
            while changed and len(collected) < max_replies + max_depth:
                changed = False
                for wmid in sorted(by_win):
                    if wmid in collected:
                        continue
                    wrec = by_win[wmid]
                    if wrec.reply_to_message_id and wrec.reply_to_message_id in collected:
                        collected[wmid] = wrec
                        changed = True

            ordered = [collected[k].to_sanitized_dict() for k in sorted(collected)]
            return {
                "chat_id": chat.chat_id,
                "label": redact_text(chat.label),
                "requested_message_id": mid,
                "root_message_id": root_id,
                "messages": ordered,
            }

        if name == "tg_get_context_around":
            chat = self.resolve_allowed_chat(args.get("chat_id"))
            mid = args.get("message_id")
            if type(mid) is not int or mid <= 0:
                raise ValueError("message_id must be a positive integer")
            before = min(max(int(args.get("before", 15)), 0), 50)
            after = min(max(int(args.get("after", 30)), 0), 100)
            recs = self._backend.get_context_around(chat.chat_id, mid, before=before, after=after)
            dedup = {r.message_id: r for r in recs}
            return {
                "chat_id": chat.chat_id,
                "label": redact_text(chat.label),
                "anchor_message_id": mid,
                "messages": [dedup[k].to_sanitized_dict() for k in sorted(dedup)],
            }

        if name == "tg_search_chat":
            chat = self.resolve_allowed_chat(args.get("chat_id"))
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query must be non-empty")
            limit = min(max(int(args.get("limit", 30)), 1), 100)
            min_id = max(int(args.get("min_id", 0)), 0)
            max_id = max(int(args.get("max_id", 0)), 0)
            recs = self._backend.search_chat(chat.chat_id, query, limit=limit, min_id=min_id, max_id=max_id)
            dedup = {r.message_id: r for r in recs}
            return {
                "chat_id": chat.chat_id,
                "label": redact_text(chat.label),
                "query": redact_text(query),
                "messages": [dedup[k].to_sanitized_dict() for k in sorted(dedup)],
            }

        raise ValueError(f"unknown tool: {name!r}")

    def handle_jsonrpc(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        """Handle a single JSON-RPC 2.0 MCP request; returns (http_status, response_dict_or_None)."""
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"}}
        method = str(payload.get("method") or "")
        req_id = payload.get("id")
        is_notification = "id" not in payload
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        if method == "notifications/initialized" or (is_notification and method.startswith("notifications/")):
            return 202, None

        if method == "initialize":
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "autofixer-telegram-mcp", "version": "0.1.0"},
                },
            }

        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools()}}

        if method == "tools/call":
            p_dict: dict[str, Any] = params if isinstance(params, dict) else {}
            tname = str(p_dict.get("name") or "")
            targs = p_dict.get("arguments")
            try:
                res = self.call_tool(tname, targs if isinstance(targs, dict) else {})
                return 200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "structuredContent": res,
                        "isError": False,
                    },
                }
            except (PermissionError, ValueError, OSError) as exc:
                err_txt = redact_text(str(exc))
                return 200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": err_txt}],
                        "isError": True,
                    },
                }

        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def create_telegram_mcp_http_server(
    service: TelegramMcpService,
    *,
    host: str = "127.0.0.1",
    port: int = 8425,
    bearer_token: str,
) -> ThreadingHTTPServer:
    """Create a Streamable HTTP MCP server requiring strict Bearer authentication."""
    expected_token = bearer_token.strip()
    if not expected_token:
        raise ValueError("bearer_token must be non-empty")

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: dict[str, Any] | None, *, extra_headers: dict[str, str] | None = None) -> None:
            raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = (self.headers.get("Authorization") or "").strip()
            if not auth.lower().startswith("bearer "):
                return False
            supplied = auth[7:].strip()
            return bool(supplied) and hmac.compare_digest(supplied, expected_token)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/healthz":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "autofixer-telegram-mcp",
                        "allowed_chats": len(service._allowed),
                    },
                )
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/mcp":
                self._send_json(404, {"error": "not found"})
                return
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid content-length"})
                return
            if length <= 0 or length > 2 * 1024 * 1024:
                self._send_json(400, {"error": "invalid body size"})
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return
            status, resp = service.handle_jsonrpc(payload)
            extra: dict[str, str] = {}
            if isinstance(payload, dict) and payload.get("method") == "initialize":
                extra["Mcp-Session-Id"] = uuid.uuid4().hex
            self._send_json(status, resp, extra_headers=extra)

    return ThreadingHTTPServer((host, port), _Handler)


class TelethonReaderBackend:
    """Lazy-imported strictly read-only Telethon MTProto client running on a dedicated asyncio thread."""

    def __init__(self, *, api_id: int, api_hash: str, session_path: Path):
        try:
            import asyncio
            from telethon import TelegramClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Telethon is not installed. Run telegram-mcp using a Python environment with `telethon` installed."
            ) from exc

        self._asyncio = asyncio
        self._session_path = Path(session_path).expanduser()
        self._session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._loop = asyncio.new_event_loop()
        self._client = TelegramClient(str(self._session_path), int(api_id), str(api_hash), loop=self._loop)
        self._ready = threading.Event()
        self._start_error: Exception | None = None
        self._entity_cache: dict[str, Any] = {}
        self._thread = threading.Thread(target=self._run_loop, name="telethon-mcp-loop", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=30)
        if self._start_error is not None:
            raise self._start_error

    def _run_loop(self) -> None:
        self._asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._startup())
        except Exception as exc:  # pragma: no cover - live network startup
            self._start_error = exc
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    async def _startup(self) -> None:
        await self._client.connect()
        if not await self._client.is_user_authorized():
            raise RuntimeError(
                f"Telethon session is not authorized: {self._session_path}. "
                "Run `python3 -m autofixer.cli telegram-mcp-login --config <path>` once to sign in."
            )
        # Warm dialog cache so numeric supergroup IDs resolve reliably
        await self._client.get_dialogs(limit=200)

    def _call(self, coro: Any, timeout: float = 30.0) -> Any:
        fut = self._asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    async def _resolve_entity(self, chat_id: str) -> Any:
        if chat_id in self._entity_cache:
            return self._entity_cache[chat_id]
        target: int | str = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        ent = await self._client.get_entity(target)
        self._entity_cache[chat_id] = ent
        return ent

    @staticmethod
    def _to_record(chat_id: str, msg: Any) -> ChatMessageRecord | None:
        if msg is None or not getattr(msg, "id", None):
            return None
        sender_name = ""
        sender = getattr(msg, "sender", None)
        if sender is not None:
            uname = getattr(sender, "username", None)
            first = getattr(sender, "first_name", None) or ""
            last = getattr(sender, "last_name", None) or ""
            title = getattr(sender, "title", None) or ""
            full = " ".join(p for p in (first, last) if p).strip()
            if uname and full:
                sender_name = f"{full} (@{uname})"
            else:
                sender_name = (f"@{uname}" if uname else "") or full or title
        if not sender_name and getattr(msg, "sender_id", None) is not None:
            sender_name = f"user:{msg.sender_id}"
        dt = getattr(msg, "date", None)
        date_iso = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt is not None else ""
        rep_id = getattr(msg, "reply_to_msg_id", None)
        media = getattr(msg, "media", None)
        media_type = type(media).__name__ if media is not None else ""
        text = getattr(msg, "message", None) or getattr(msg, "raw_text", None) or ""
        return ChatMessageRecord(
            chat_id=str(chat_id),
            message_id=int(msg.id),
            date=date_iso,
            sender=sender_name,
            text=str(text),
            reply_to_message_id=int(rep_id) if rep_id else None,
            has_media=media is not None,
            media_type=media_type,
        )

    def get_messages(self, chat_id: str, message_ids: list[int]) -> list[ChatMessageRecord]:
        async def _op() -> list[ChatMessageRecord]:
            ent = await self._resolve_entity(chat_id)
            raw = await self._client.get_messages(ent, ids=message_ids)
            items = raw if isinstance(raw, list) else ([raw] if raw is not None else [])
            out: list[ChatMessageRecord] = []
            for m in items:
                if m is not None:
                    await m.get_sender()
                    rec = self._to_record(chat_id, m)
                    if rec is not None:
                        out.append(rec)
            return out

        return self._call(_op())

    def get_replies(self, chat_id: str, root_message_id: int, *, limit: int = 80) -> list[ChatMessageRecord]:
        async def _op() -> list[ChatMessageRecord]:
            ent = await self._resolve_entity(chat_id)
            out: list[ChatMessageRecord] = []
            try:
                async for m in self._client.iter_messages(ent, reply_to=root_message_id, limit=limit):
                    await m.get_sender()
                    rec = self._to_record(chat_id, m)
                    if rec is not None:
                        out.append(rec)
            except Exception:
                # Some non-forum groups do not support server-side reply_to filtering; caller also scans context window.
                return out
            return out

        return self._call(_op())

    def get_context_around(
        self,
        chat_id: str,
        message_id: int,
        *,
        before: int = 15,
        after: int = 30,
    ) -> list[ChatMessageRecord]:
        async def _op() -> list[ChatMessageRecord]:
            ent = await self._resolve_entity(chat_id)
            out: list[ChatMessageRecord] = []
            anchor = await self._client.get_messages(ent, ids=message_id)
            if anchor is not None:
                await anchor.get_sender()
                rec = self._to_record(chat_id, anchor)
                if rec is not None:
                    out.append(rec)
            if before > 0:
                async for m in self._client.iter_messages(ent, max_id=message_id, limit=before):
                    await m.get_sender()
                    rec = self._to_record(chat_id, m)
                    if rec is not None:
                        out.append(rec)
            if after > 0:
                async for m in self._client.iter_messages(ent, min_id=message_id, reverse=True, limit=after):
                    await m.get_sender()
                    rec = self._to_record(chat_id, m)
                    if rec is not None:
                        out.append(rec)
            return out

        return self._call(_op())

    def search_chat(
        self,
        chat_id: str,
        query: str,
        *,
        limit: int = 30,
        min_id: int = 0,
        max_id: int = 0,
    ) -> list[ChatMessageRecord]:
        async def _op() -> list[ChatMessageRecord]:
            ent = await self._resolve_entity(chat_id)
            out: list[ChatMessageRecord] = []
            kwargs: dict[str, Any] = {"search": query, "limit": limit}
            if min_id > 0:
                kwargs["min_id"] = min_id
            if max_id > 0:
                kwargs["max_id"] = max_id
            async for m in self._client.iter_messages(ent, **kwargs):
                await m.get_sender()
                rec = self._to_record(chat_id, m)
                if rec is not None:
                    out.append(rec)
            return out

        return self._call(_op())

    def close(self) -> None:
        if self._loop.is_running():
            try:
                self._call(self._client.disconnect(), timeout=5.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5.0)


def run_interactive_telegram_login(config: TelegramMcpConfig) -> Path:
    """One-time interactive MTProto sign-in creating a 0600 Telethon session file."""
    try:
        from telethon.sync import TelegramClient  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Telethon is not installed. Run with the virtualenv that has `telethon` installed."
        ) from exc

    api_id_raw = os.environ.get(config.api_id_env, "").strip()
    api_hash = os.environ.get(config.api_hash_env, "").strip()
    if not api_id_raw or not api_hash:
        raise ValueError(f"Set {config.api_id_env} and {config.api_hash_env} before running login")
    session_path = config.session_path.expanduser()
    session_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TelegramClient(str(session_path), int(api_id_raw), api_hash) as client:
        client.start()
        me = client.get_me()
        uname = getattr(me, "username", "") or getattr(me, "first_name", "")
        print(f"Signed in as {uname}; verifying allowlisted chats...")
        client.get_dialogs(limit=200)
        for ch in config.allowed_chats:
            target: int | str = int(ch.chat_id) if ch.chat_id.lstrip("-").isdigit() else ch.chat_id
            try:
                ent = client.get_entity(target)
                print(f"  OK {ch.chat_id} ({ch.label or getattr(ent, 'title', '')})")
            except Exception as exc:
                print(f"  WARN {ch.chat_id} ({ch.label}): {exc}")
    for candidate in (session_path, Path(f"{session_path}.session")):
        if candidate.is_file():
            os.chmod(candidate, 0o600)
    return session_path
