"""Offline Telegram Desktop JSON export backfill reusing channel filters and idempotent intake."""
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from ..control.service import AuthContext, ControlService
from ..core.security import redact_text
from .channels import ChannelMatcher, ChatChannelRule
from .telegram import TelegramBotAdapter


def extract_telegram_text(raw: Any) -> str:
    """Normalize Telegram Desktop message text/caption (plain str or mixed entity list)."""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "".join(parts).strip()
    return ""


def normalize_export_chat_id(export_data: dict[str, Any], *, override_chat_id: str = "") -> str:
    if override_chat_id.strip():
        return override_chat_id.strip()
    raw_id = str(export_data.get("id", "")).strip()
    if not raw_id:
        raise ValueError("export JSON is missing chat id; pass --chat-id explicitly")
    chat_type = str(export_data.get("type", "")).strip().lower()
    if raw_id.startswith("-"):
        return raw_id
    if chat_type in ("private_supergroup", "public_supergroup", "private_channel", "public_channel"):
        return f"-100{raw_id}"
    if chat_type == "private_group":
        return f"-{raw_id}"
    return raw_id


def _parse_iso_ts(value: str) -> datetime | None:
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if len(s) == 10:
        s = s + "T00:00:00+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"invalid ISO date/timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def import_telegram_export(
    *,
    export_path: Path,
    service: ControlService,
    matcher: ChannelMatcher,
    channel_id: str = "",
    chat_id_override: str = "",
    since: str = "",
    limit: int = 0,
    apply: bool = False,
    reply: bool = False,
    bot_adapter: TelegramBotAdapter | None = None,
) -> dict[str, Any]:
    target = Path(export_path)
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"export JSON file required (no symlinks): {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise ValueError("invalid Telegram Desktop export JSON (expected object with messages list)")

    chat_id = normalize_export_chat_id(data, override_chat_id=chat_id_override)
    since_dt = _parse_iso_ts(since) if since else None

    selected_rules: list[ChatChannelRule]
    if channel_id:
        rule = matcher.get_rule(channel_id)
        if rule is None:
            raise ValueError(f"unknown channel rule id: {channel_id!r}")
        selected_rules = [rule]
    else:
        selected_rules = matcher.rules_for_chat(chat_id)
        if not selected_rules:
            raise ValueError(f"no enabled channel rules found for chat_id={chat_id!r}")

    scanned = 0
    skipped = 0
    already_imported = 0
    matched_items: list[dict[str, Any]] = []
    created_items: list[dict[str, Any]] = []
    reply_errors: list[dict[str, Any]] = []

    for entry in data["messages"]:
        if not isinstance(entry, dict) or entry.get("type") != "message":
            skipped += 1
            continue
        msg_id = str(entry.get("id", "")).strip()
        if not msg_id:
            skipped += 1
            continue

        msg_date_raw = str(entry.get("date", "")).strip()
        if since_dt is not None and msg_date_raw:
            msg_dt = _parse_iso_ts(msg_date_raw)
            if msg_dt is not None and msg_dt < since_dt:
                skipped += 1
                continue

        text = extract_telegram_text(entry.get("text")) or extract_telegram_text(entry.get("caption"))
        if not text:
            skipped += 1
            continue

        scanned += 1
        matched_rule: ChatChannelRule | None = None
        match_reason = ""
        for r in selected_rules:
            mres = matcher.match_rule(r, text)
            if mres.matched and mres.rule is not None:
                matched_rule = mres.rule
                match_reason = mres.reason
                break
        if matched_rule is None:
            skipped += 1
            continue

        idem = f"msg:telegram:{chat_id}:{msg_id}"
        existing = service.store.get_idempotency(idem)
        if existing is not None:
            already_imported += 1
            continue

        sender_raw = str(entry.get("from_id") or entry.get("from") or "unknown")
        preview = redact_text(text)[:200]
        item_info: dict[str, Any] = {
            "message_id": msg_id,
            "date": msg_date_raw,
            "channel_id": matched_rule.id,
            "project_id": matched_rule.project_id,
            "mode": matched_rule.mode,
            "reason": match_reason,
            "preview": preview,
        }
        matched_items.append(item_info)

        if apply:
            auth = AuthContext(actor=f"telegram_import:{sender_raw}", scope="intake")
            res = service.submit_intake(
                auth,
                source="telegram_import",
                text=text,
                project_id=matched_rule.project_id,
                create_ticket=(matched_rule.mode == "ticket"),
                labels=matched_rule.labels,
                task_type=matched_rule.task_type,
                idempotency_key=idem,
            )
            ref = res["idea"].get("ticket_key") or res["idea"]["idea_id"][:8]
            created_entry = dict(item_info, ref=ref, ticket_key=res["idea"].get("ticket_key", ""))
            created_items.append(created_entry)

            if reply and bot_adapter is not None:
                reply_text = matched_rule.reply_template.format(
                    ref=ref,
                    ticket=ref,
                    project=matched_rule.project_id or "inbox",
                    channel=matched_rule.id,
                )
                try:
                    bot_adapter.send_message(
                        chat_id,
                        reply_text,
                        reply_to_message_id=msg_id if matched_rule.reply_to_message else "",
                    )
                except Exception as exc:
                    reply_errors.append({"message_id": msg_id, "error": f"{type(exc).__name__}: {exc}"})

        if limit > 0 and len(matched_items) >= limit:
            break

    return {
        "ok": True,
        "apply": apply,
        "chat_id": chat_id,
        "scanned": scanned,
        "skipped": skipped,
        "already_imported": already_imported,
        "matched": len(matched_items),
        "created": len(created_items),
        "items": created_items if apply else matched_items,
        "reply_errors": reply_errors,
    }
