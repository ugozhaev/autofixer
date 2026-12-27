"""Telegram Bot API adapter using MessengerGateway with strict allowlist enforcement."""
import json
import os
from typing import Any, Callable
import urllib.request

from .base import IncomingMessage, MessengerGateway


class TelegramBotAdapter:
    def __init__(
        self,
        gateway: MessengerGateway,
        *,
        token_env: str = "AUTOFIXER_TELEGRAM_BOT_TOKEN",
        api_base: str = "https://api.telegram.org",
        http_call: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.gateway = gateway
        self.token_env = token_env
        self.api_base = api_base.rstrip("/")
        self._http_call = http_call

    def _call_api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def process_update(self, update: dict[str, Any]) -> str | None:
        if "callback_query" in update:
            cb = update["callback_query"]
            msg = IncomingMessage(
                platform="telegram",
                user_id=str((cb.get("from") or {}).get("id", "")),
                chat_id=str(((cb.get("message") or {}).get("chat") or {}).get("id", "")),
                text="",
                message_id=str(cb.get("id", "")),
                callback_data=str(cb.get("data", "")),
            )
            reply = self.gateway.handle(msg)
            if reply is not None:
                self._call_api("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": reply[:180]})
            return reply

        message = update.get("message")
        if not isinstance(message, dict):
            return None
        msg = IncomingMessage(
            platform="telegram",
            user_id=str((message.get("from") or {}).get("id", "")),
            chat_id=str((message.get("chat") or {}).get("id", "")),
            text=str(message.get("text") or ""),
            message_id=str(message.get("message_id", "")),
        )
        reply = self.gateway.handle(msg)
        if reply is not None:
            self._call_api("sendMessage", {"chat_id": msg.chat_id, "text": reply})
        return reply
