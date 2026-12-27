"""Messenger gateway base with strict allowlist auth and command/idea dispatch over ControlService."""
from dataclasses import dataclass
from typing import Any

from ..control.service import AuthContext, ControlService, ForbiddenError, NotFoundError
from ..core.security import redact_text


@dataclass(frozen=True)
class IncomingMessage:
    platform: str
    user_id: str
    chat_id: str
    text: str
    message_id: str = ""
    callback_data: str = ""


class MessengerGateway:
    """Enforces sender allowlists and routes commands/ideas exclusively through ControlService."""

    def __init__(
        self,
        service: ControlService,
        *,
        allowed_user_ids: set[str],
        allowed_chat_ids: set[str] | None = None,
    ):
        self.service = service
        self.allowed_user_ids = {str(u) for u in allowed_user_ids}
        self.allowed_chat_ids = {str(c) for c in allowed_chat_ids} if allowed_chat_ids is not None else None

    def is_authorized(self, msg: IncomingMessage) -> bool:
        if str(msg.user_id) not in self.allowed_user_ids:
            return False
        if self.allowed_chat_ids is not None and str(msg.chat_id) not in self.allowed_chat_ids:
            return False
        return True

    def handle(self, msg: IncomingMessage) -> str | None:
        if not self.is_authorized(msg):
            return None

        auth = AuthContext(actor=f"{msg.platform}:{msg.user_id}", scope="control")
        idem = f"msg:{msg.platform}:{msg.chat_id}:{msg.message_id}" if msg.message_id else None

        if msg.callback_data:
            return self._handle_callback(auth, msg.callback_data, idem)

        text = msg.text.strip()
        if not text:
            return "Empty message."

        parts = text.split(maxsplit=2)
        cmd = parts[0].split("@", 1)[0].lower()
        is_group = str(msg.chat_id) != str(msg.user_id)
        try:
            if cmd in ("/start", "/help"):
                return (
                    "Autofixer Bot ready.\n"
                    "/status — статус проектов и бюджетов\n"
                    "/pause [project] | /resume [project] — пауза/запуск\n"
                    "/approve <id> | /reject <id> — подтверждение шага\n"
                    "/idea <текст> — записать идею в инбокс\n"
                    "/task <project> <текст> — создать задачу\n"
                    "/chatid — показать ID этого чата"
                )
            if cmd == "/chatid":
                return f"chat_id: {msg.chat_id} | user_id: {msg.user_id}"
            if cmd == "/status":
                st = self.service.get_status(auth)
                b = st["budgets"]
                return (
                    f"Projects: {len(st['projects'])}, pending approvals: {st['pending_approvals']}, "
                    f"global paused: {b['global_paused']}, daily cost: ${b['global_daily_cost_usd']:.4f}"
                )
            if cmd == "/pause":
                proj = parts[1] if len(parts) > 1 else None
                res = self.service.pause(auth, project_id=proj, reason="messenger", idempotency_key=idem)
                return f"Paused ({res['scope']})."
            if cmd == "/resume":
                proj = parts[1] if len(parts) > 1 else None
                res = self.service.resume(auth, project_id=proj, idempotency_key=idem)
                return f"Resumed ({res['scope']})."
            if cmd == "/approve" and len(parts) > 1:
                res = self.service.decide_approval(auth, parts[1], decision="approved", idempotency_key=idem)
                return f"Approval {res['approval']['approval_id']} -> approved."
            if cmd == "/reject" and len(parts) > 1:
                res = self.service.decide_approval(auth, parts[1], decision="rejected", idempotency_key=idem)
                return f"Approval {res['approval']['approval_id']} -> rejected."
            if cmd == "/idea":
                body = text[len("/idea") :].strip()
                res = self.service.submit_intake(
                    auth, source=msg.platform, text=body, create_ticket=False, idempotency_key=idem
                )
                return f"Idea saved ({res['idea']['idea_id'][:8]})."
            if cmd == "/task" and len(parts) >= 3:
                project_id, body = parts[1], parts[2]
                res = self.service.submit_intake(
                    auth,
                    source=msg.platform,
                    text=body,
                    project_id=project_id,
                    create_ticket=True,
                    idempotency_key=idem,
                )
                ticket = res["idea"].get("ticket_key") or res["idea"]["idea_id"][:8]
                return f"Task submitted for {project_id} ({ticket})."
            if is_group and not text.startswith("/"):
                # In group chats, capture plain messages only when explicitly configured as tracked chats.
                if self.allowed_chat_ids is None or str(msg.chat_id) not in self.allowed_chat_ids:
                    return None
            # Plain free-form message from an authorized operator goes to idea inbox safely
            res = self.service.submit_intake(
                auth, source=msg.platform, text=text, create_ticket=False, idempotency_key=idem
            )
            return f"Saved to inbox ({res['idea']['idea_id'][:8]}). Use /task <project> <desc> to create a ticket."
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return f"Error: {redact_text(str(exc))}"

    def _handle_callback(self, auth: AuthContext, data: str, idem: str | None) -> str:
        if ":" not in data:
            return "Invalid action."
        action, approval_id = data.split(":", 1)
        if action == "approve":
            res = self.service.decide_approval(auth, approval_id, decision="approved", idempotency_key=idem)
            return f"Approval {res['approval']['approval_id']} -> approved."
        if action == "reject":
            res = self.service.decide_approval(auth, approval_id, decision="rejected", idempotency_key=idem)
            return f"Approval {res['approval']['approval_id']} -> rejected."
        return "Unsupported action."
