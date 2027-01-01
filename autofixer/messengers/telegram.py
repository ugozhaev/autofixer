"""Telegram Bot API adapter with allowlist auth, channel watch replies, proxy support, and long-polling."""
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from uuid import uuid4

from .base import IncomingMessage, MessengerGateway, OutgoingReply, validate_https_webapp_url

logger = logging.getLogger("autofixer.messengers.telegram")


def _build_reply_markup(out: OutgoingReply) -> dict[str, Any] | None:
    rows: list[list[dict[str, Any]]] = []
    if out.buttons:
        btns = [{"text": label, "callback_data": cdata} for label, cdata in out.buttons]
        for i in range(0, len(btns), 2):
            rows.append(btns[i : i + 2])
    for label, url in out.webapp_buttons:
        clean_url = validate_https_webapp_url(url)
        if clean_url:
            rows.append([{"text": label, "web_app": {"url": clean_url}}])
    return {"inline_keyboard": rows} if rows else None


def _build_opener(proxy_url: str = "") -> urllib.request.OpenerDirector:
    url = proxy_url or os.environ.get("AUTOFIXER_TELEGRAM_PROXY") or os.environ.get("HTTPS_PROXY") or os.environ.get("ALL_PROXY") or ""
    if url:
        return urllib.request.build_opener(urllib.request.ProxyHandler({"http": url, "https": url}))
    return urllib.request.build_opener()


class TelegramBotAdapter:
    def __init__(
        self,
        gateway: MessengerGateway,
        *,
        token_env: str = "AUTOFIXER_TELEGRAM_BOT_TOKEN",
        api_base: str = "https://api.telegram.org",
        proxy_url: str = "",
        http_call: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.gateway = gateway
        self.token_env = token_env
        self.api_base = api_base.rstrip("/")
        self.proxy_url = proxy_url
        self._http_call = http_call

    def _call_api(self, method: str, payload: dict[str, Any], *, timeout: int = 35) -> dict[str, Any]:
        if self._http_call is not None:
            return self._http_call(method, payload)
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise RuntimeError(f"missing Telegram bot token in {self.token_env}")
        req = urllib.request.Request(
            f"{self.api_base}/bot{token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        opener = _build_opener(self.proxy_url)
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _call_api_multipart(
        self,
        method: str,
        body: bytes,
        content_type: str,
        *,
        timeout: int = 35,
    ) -> dict[str, Any]:
        token = os.environ.get(self.token_env, "").strip()
        if not token:
            raise RuntimeError(f"missing Telegram bot token in {self.token_env}")
        req = urllib.request.Request(
            f"{self.api_base}/bot{token}/{method}",
            data=body,
            method="POST",
            headers={"Content-Type": content_type},
        )
        opener = _build_opener(self.proxy_url)
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def send_photo(
        self,
        chat_id: str,
        photo_path: Path | str,
        caption: str = "",
        *,
        reply_to_message_id: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        p = Path(photo_path)
        clean_caption = str(caption or "")
        try:
            if not p.is_file() or p.is_symlink():
                raise FileNotFoundError(str(p))
            img_bytes = p.read_bytes()
            ext = p.suffix.lower()
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(ext, "application/octet-stream")
            boundary = f"----AutofixerBoundary{uuid4().hex}"
            parts: list[bytes] = []

            def _add_field(name: str, val: str) -> None:
                parts.append(
                    (
                        f"--{boundary}\r\n"
                        f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                        f"{val}\r\n"
                    ).encode("utf-8")
                )

            _add_field("chat_id", str(chat_id))
            if clean_caption:
                _add_field("caption", clean_caption[:1024])
            if reply_to_message_id and reply_to_message_id.isdigit():
                _add_field("reply_to_message_id", reply_to_message_id)
            if reply_markup is not None:
                _add_field("reply_markup", json.dumps(reply_markup, ensure_ascii=False))
            safe_name = p.name.replace('"', "_")
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="photo"; filename="{safe_name}"\r\n'
                    f"Content-Type: {mime}\r\n\r\n"
                ).encode("utf-8")
                + img_bytes
                + b"\r\n"
            )
            parts.append(f"--{boundary}--\r\n".encode("utf-8"))
            body = b"".join(parts)
            res = self._call_api_multipart(
                "sendPhoto",
                body,
                f"multipart/form-data; boundary={boundary}",
            )
            if res.get("ok"):
                return res
        except Exception as exc:
            logger.warning("send_photo failed (%s); falling back to send_message", exc)
        return self.send_message(
            chat_id,
            clean_caption or f"(UI screenshot: {p.name})",
            reply_to_message_id=reply_to_message_id,
            reply_markup=reply_markup,
        )

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to_message_id: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_to_message_id and reply_to_message_id.isdigit():
            payload["reply_to_message_id"] = int(reply_to_message_id)
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call_api("sendMessage", payload)

    def get_me(self) -> dict[str, Any]:
        res = self._call_api("getMe", {}, timeout=15)
        if not res.get("ok"):
            raise RuntimeError("Telegram getMe failed")
        return dict(res.get("result") or {})

    def configure_menu_button(self, webapp_url: str = "", *, text: str = "Панель") -> bool:
        """Configure the persistent Telegram chat menu button opening the Mini App."""
        url = validate_https_webapp_url(webapp_url or self.gateway.webapp_url)
        if not url:
            return False
        res = self._call_api(
            "setChatMenuButton",
            {
                "menu_button": {
                    "type": "web_app",
                    "text": text,
                    "web_app": {"url": url},
                }
            },
            timeout=15,
        )
        return bool(res.get("ok"))

    def process_update(self, update: dict[str, Any]) -> str | None:
        if "my_chat_member" in update:
            mc = update["my_chat_member"]
            chat = mc.get("chat") or {}
            status = (mc.get("new_chat_member") or {}).get("status", "")
            logger.info(
                "Bot membership changed: chat_id=%s type=%s status=%s",
                chat.get("id"),
                chat.get("type"),
                status,
            )
            return None

        if "callback_query" in update:
            cb = update["callback_query"]
            sender = cb.get("from") or {}
            msg = IncomingMessage(
                platform="telegram",
                user_id=str(sender.get("id", "")),
                chat_id=str(((cb.get("message") or {}).get("chat") or {}).get("id", "")),
                text="",
                message_id=str(cb.get("id", "")),
                callback_data=str(cb.get("data", "")),
                is_bot=bool(sender.get("is_bot", False)),
            )
            out = self.gateway.handle_reply(msg)
            if out is not None:
                logger.info("Handled callback chat_id=%s user_id=%s", msg.chat_id, msg.user_id)
                self._call_api("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": out.text[:180]})
                cb_msg = cb.get("message") or {}
                if cb_msg.get("message_id") is not None and msg.chat_id:
                    try:
                        self._call_api(
                            "editMessageReplyMarkup",
                            {
                                "chat_id": msg.chat_id,
                                "message_id": cb_msg["message_id"],
                                "reply_markup": {"inline_keyboard": []},
                            },
                        )
                    except Exception:
                        pass
                if msg.chat_id:
                    self.send_message(msg.chat_id, out.text, reply_markup=_build_reply_markup(out))
                return out.text
            return None

        message = update.get("message")
        if not isinstance(message, dict):
            return None
        sender = message.get("from") or {}
        reply_to = message.get("reply_to_message") or {}
        reply_text = str(reply_to.get("text") or reply_to.get("caption") or "") if isinstance(reply_to, dict) else ""
        reply_id = str(reply_to.get("message_id", "")) if isinstance(reply_to, dict) and reply_to.get("message_id") is not None else ""
        reply_from = (reply_to.get("from") or {}) if isinstance(reply_to, dict) else {}
        reply_is_bot = bool(reply_from.get("is_bot", False)) if isinstance(reply_from, dict) else False
        msg = IncomingMessage(
            platform="telegram",
            user_id=str(sender.get("id", "")),
            chat_id=str((message.get("chat") or {}).get("id", "")),
            text=str(message.get("text") or message.get("caption") or ""),
            message_id=str(message.get("message_id", "")),
            is_bot=bool(sender.get("is_bot", False)),
            sender_name=str(sender.get("username") or sender.get("first_name") or ""),
            reply_to_text=reply_text,
            reply_to_message_id=reply_id,
            reply_to_is_bot=reply_is_bot,
            forwarded=bool(message.get("forward_origin") or message.get("forward_from") or message.get("forward_date")),
        )
        out = self.gateway.handle_reply(msg)
        if out is not None:
            logger.info("Handled message chat_id=%s user_id=%s", msg.chat_id, msg.user_id)
            self.send_message(
                msg.chat_id,
                out.text,
                reply_to_message_id=out.reply_to_message_id,
                reply_markup=_build_reply_markup(out),
            )
            return out.text
        if msg.text.strip():
            logger.info("Ignored message chat_id=%s user_id=%s", msg.chat_id, msg.user_id)
        return None

    def poll_once(self, *, offset: int = 0, poll_timeout: int = 25) -> tuple[int, int]:
        """Fetch updates once and return (next_offset, processed_count)."""
        res = self._call_api(
            "getUpdates",
            {"offset": offset, "timeout": poll_timeout, "allowed_updates": ["message", "callback_query", "my_chat_member"]},
            timeout=poll_timeout + 15,
        )
        updates = res.get("result") or []
        next_offset = offset
        processed = 0
        for upd in updates:
            uid = int(upd.get("update_id", 0))
            if uid >= next_offset:
                next_offset = uid + 1
            try:
                if self.process_update(upd) is not None:
                    processed += 1
            except Exception as exc:
                logger.warning(
                    "Telegram update %s failed (%s: %s); skipping to avoid retry storm",
                    uid,
                    type(exc).__name__,
                    str(exc)[:180],
                )
        return next_offset, processed

    def run_polling(self, *, poll_timeout: int = 25) -> None:
        offset = 0
        logger.info("Starting Telegram long-polling loop")
        if self.gateway.webapp_url:
            try:
                if self.configure_menu_button():
                    logger.info("Configured Telegram Mini App menu button")
            except Exception as exc:
                logger.warning("Failed to configure Telegram Mini App menu button (%s)", type(exc).__name__)
        while True:
            try:
                offset, _ = self.poll_once(offset=offset, poll_timeout=poll_timeout)
            except (urllib.error.URLError, OSError, RuntimeError, ValueError) as exc:
                logger.warning("Telegram poll error (%s), retrying in 5s", type(exc).__name__)
                time.sleep(5)
