"""Messenger gateway base with strict allowlist auth, channel watch rules, and ControlService dispatch."""
from dataclasses import dataclass

from ..control.service import AuthContext, ControlService, ForbiddenError, NotFoundError
from ..core.security import redact_text
from ..workflows.sprints import format_sprint_summary_text
from .channels import ChannelMatcher, ChatChannelRule, is_resolution_hint


@dataclass(frozen=True)
class IncomingMessage:
    platform: str
    user_id: str
    chat_id: str
    text: str
    message_id: str = ""
    callback_data: str = ""
    is_bot: bool = False
    sender_name: str = ""
    reply_to_text: str = ""
    reply_to_message_id: str = ""
    forwarded: bool = False


@dataclass(frozen=True)
class OutgoingReply:
    text: str
    reply_to_message_id: str = ""
    buttons: tuple[tuple[str, str], ...] = ()


class MessengerGateway:
    """Enforces sender allowlists, intake-only channel isolation, and routes all actions via ControlService."""

    def __init__(
        self,
        service: ControlService,
        *,
        allowed_user_ids: set[str],
        allowed_chat_ids: set[str] | None = None,
        channel_matcher: ChannelMatcher | None = None,
    ):
        self.service = service
        self.allowed_user_ids = {str(u) for u in allowed_user_ids}
        self.allowed_chat_ids = {str(c) for c in allowed_chat_ids} if allowed_chat_ids is not None else None
        self.channel_matcher = channel_matcher

    def is_admin(self, user_id: str) -> bool:
        return str(user_id) in self.allowed_user_ids

    def is_authorized(self, msg: IncomingMessage) -> bool:
        if msg.is_bot:
            return False
        if not self.is_admin(msg.user_id):
            return False
        if self.allowed_chat_ids is not None and str(msg.chat_id) not in self.allowed_chat_ids:
            return False
        return True

    def handle(self, msg: IncomingMessage) -> str | None:
        out = self.handle_reply(msg)
        return out.text if out is not None else None

    def handle_reply(self, msg: IncomingMessage) -> OutgoingReply | None:
        if msg.is_bot:
            return None

        if msg.callback_data:
            if not self.is_authorized(msg):
                return None
            auth = AuthContext(actor=f"{msg.platform}:{msg.user_id}", scope="control")
            idem = f"msg:{msg.platform}:{msg.chat_id}:{msg.message_id}" if msg.message_id else None
            return self._handle_callback(auth, msg.callback_data, idem)

        text = msg.text.strip()
        if not text:
            return None

        is_command = text.startswith("/")
        if is_command:
            if not self.is_authorized(msg):
                return None
            return self._handle_admin_command(msg, text)

        # Evaluate configured group/channel watch rules first (intake-only scope for non-admins)
        if self.channel_matcher is not None:
            chat_rules = self.channel_matcher.rules_for_chat(msg.chat_id)
            if chat_rules:
                return self._handle_watched_channel(msg, text, chat_rules)

        # Fallback to existing authorized-operator behavior for private/allowed chats
        if not self.is_authorized(msg):
            return None

        is_group = str(msg.chat_id) != str(msg.user_id)
        if is_group:
            if self.allowed_chat_ids is None or str(msg.chat_id) not in self.allowed_chat_ids:
                return None

        auth = AuthContext(actor=f"{msg.platform}:{msg.user_id}", scope="intake")
        idem = f"msg:{msg.platform}:{msg.chat_id}:{msg.message_id}" if msg.message_id else None
        try:
            res = self.service.submit_intake(
                auth, source=msg.platform, text=text, create_ticket=False, idempotency_key=idem
            )
            return OutgoingReply(
                text=f"Saved to inbox ({res['idea']['idea_id'][:8]}). Use /task <project> <desc> to create a ticket."
            )
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(text=f"Error: {redact_text(str(exc))}")

    def _handle_watched_channel(
        self,
        msg: IncomingMessage,
        text: str,
        chat_rules: list[ChatChannelRule],
    ) -> OutgoingReply | None:
        assert self.channel_matcher is not None
        chat_project_ids = sorted({r.project_id for r in chat_rules if r.project_id})
        hint = is_resolution_hint(text)
        linked_thread_task = ""
        if msg.message_id:
            recorded = self.service.store.record_chat_message(
                platform=msg.platform,
                chat_id=msg.chat_id,
                message_id=msg.message_id,
                text=text,
                author=msg.sender_name or msg.user_id,
                reply_to_message_id=msg.reply_to_message_id,
                project_ids=chat_project_ids,
                is_resolution_hint=hint,
            )
            linked_thread_task = str(recorded.get("task_key") or "").strip()
        elif msg.reply_to_message_id:
            linked_thread_task = self.service.store.find_chat_thread_task_key(
                platform=msg.platform,
                chat_id=msg.chat_id,
                reply_to_message_id=msg.reply_to_message_id,
            )

        # Do not spawn a duplicate bug ticket when someone replies with a resolution update inside a tracked thread.
        if linked_thread_task and hint:
            return None

        is_admin = self.is_admin(msg.user_id)
        eligible = [r for r in chat_rules if r.allow_any_sender or is_admin]
        if not eligible:
            return None

        matched_rule: ChatChannelRule | None = None
        for rule in eligible:
            res = self.channel_matcher.match_rule(rule, text)
            if res.matched and res.rule is not None:
                matched_rule = res.rule
                break
        if matched_rule is None:
            return None

        # Non-admins and watched channels strictly receive intake-only scope.
        auth = AuthContext(actor=f"{msg.platform}:{msg.user_id}", scope="intake")
        idem = f"msg:{msg.platform}:{msg.chat_id}:{msg.message_id}" if msg.message_id else None
        return self._dispatch_channel_intake(auth, msg, matched_rule, text, idem)

    def _dispatch_channel_intake(
        self,
        auth: AuthContext,
        msg: IncomingMessage,
        rule: ChatChannelRule,
        text: str,
        idem: str | None,
    ) -> OutgoingReply:
        try:
            res = self.service.submit_intake(
                auth,
                source=msg.platform,
                text=text,
                project_id=rule.project_id,
                create_ticket=(rule.mode == "ticket"),
                labels=rule.labels,
                task_type=rule.task_type,
                idempotency_key=idem,
            )
            ticket_key = str(res["idea"].get("ticket_key") or "").strip()
            if ticket_key and msg.message_id:
                self.service.store.link_chat_message_to_task(
                    platform=msg.platform,
                    chat_id=msg.chat_id,
                    message_id=msg.message_id,
                    project_id=rule.project_id,
                    task_key=ticket_key,
                )
            ref = ticket_key or res["idea"]["idea_id"][:8]
            reply_text = rule.reply_template.format(
                ref=ref,
                ticket=ref,
                project=rule.project_id or "inbox",
                channel=rule.id,
            )
            return OutgoingReply(
                text=reply_text,
                reply_to_message_id=msg.message_id if rule.reply_to_message else "",
            )
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(
                text=f"Error: {redact_text(str(exc))}",
                reply_to_message_id=msg.message_id if rule.reply_to_message else "",
            )

    def _handle_admin_command(self, msg: IncomingMessage, text: str) -> OutgoingReply | None:
        auth = AuthContext(actor=f"{msg.platform}:{msg.user_id}", scope="control")
        idem = f"msg:{msg.platform}:{msg.chat_id}:{msg.message_id}" if msg.message_id else None
        parts = text.split(maxsplit=2)
        cmd = parts[0].split("@", 1)[0].lower()
        try:
            if cmd in ("/start", "/help"):
                return OutgoingReply(
                    text=(
                        "Autofixer Bot ready.\n"
                        "/status — статус проектов и бюджетов\n"
                        "/sprint [project] — статус активного спринта\n"
                        "/pause [project] | /resume [project] — пауза/запуск\n"
                        "/approve <id> | /reject <id> — подтверждение шага\n"
                        "/idea <текст> — записать идею в инбокс\n"
                        "/task <project> <текст> — создать задачу\n"
                        "/intake [project] — забрать сообщение из реплая в тикет\n"
                        "/chatid — показать ID этого чата"
                    )
                )
            if cmd == "/chatid":
                return OutgoingReply(text=f"chat_id: {msg.chat_id} | user_id: {msg.user_id}")
            if cmd == "/status":
                st = self.service.get_status(auth)
                b = st["budgets"]
                return OutgoingReply(
                    text=(
                        f"Projects: {len(st['projects'])}, pending approvals: {st['pending_approvals']}, "
                        f"global paused: {b['global_paused']}, daily cost: ${b['global_daily_cost_usd']:.4f}"
                    )
                )
            if cmd == "/sprint":
                sprint_proj = parts[1].strip() if len(parts) > 1 else ""
                sp = self.service.get_sprint_status(auth, project_id=sprint_proj)
                return OutgoingReply(text=format_sprint_summary_text(sp.get("items") or []))
            if cmd == "/pause":
                proj = parts[1] if len(parts) > 1 else None
                res = self.service.pause(auth, project_id=proj, reason="messenger", idempotency_key=idem)
                return OutgoingReply(text=f"Paused ({res['scope']}).")
            if cmd == "/resume":
                proj = parts[1] if len(parts) > 1 else None
                res = self.service.resume(auth, project_id=proj, idempotency_key=idem)
                return OutgoingReply(text=f"Resumed ({res['scope']}).")
            if cmd == "/approve" and len(parts) > 1:
                res = self.service.decide_approval(auth, parts[1], decision="approved", idempotency_key=idem)
                return OutgoingReply(text=f"Approval {res['approval']['approval_id']} -> approved.")
            if cmd == "/reject" and len(parts) > 1:
                res = self.service.decide_approval(auth, parts[1], decision="rejected", idempotency_key=idem)
                return OutgoingReply(text=f"Approval {res['approval']['approval_id']} -> rejected.")
            if cmd == "/idea":
                body = text[len(parts[0]) :].strip()
                res = self.service.submit_intake(
                    auth, source=msg.platform, text=body, create_ticket=False, idempotency_key=idem
                )
                return OutgoingReply(text=f"Idea saved ({res['idea']['idea_id'][:8]}).")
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
                return OutgoingReply(text=f"Task submitted for {project_id} ({ticket}).")
            if cmd == "/intake":
                return self._handle_intake_command(auth, msg, parts)
            return None
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(text=f"Error: {redact_text(str(exc))}")

    def _handle_intake_command(self, auth: AuthContext, msg: IncomingMessage, parts: list[str]) -> OutgoingReply:
        explicit_project = parts[1].strip() if len(parts) > 1 else ""
        target_text = msg.reply_to_text.strip()
        target_msg_id = msg.reply_to_message_id or msg.message_id
        if not target_text:
            if len(parts) >= 3:
                target_text = parts[2].strip()
            else:
                return OutgoingReply(
                    text="Reply to a message with /intake [project_id], or use /intake <project_id> <text>.",
                    reply_to_message_id=msg.message_id,
                )

        rule: ChatChannelRule | None = None
        if self.channel_matcher is not None:
            chat_rules = self.channel_matcher.rules_for_chat(msg.chat_id)
            if explicit_project:
                rule = next((r for r in chat_rules if r.project_id == explicit_project), None)
            elif chat_rules:
                rule = chat_rules[0]

        project_id = explicit_project or (rule.project_id if rule is not None else "")
        labels = rule.labels if rule is not None else ()
        task_type = rule.task_type if rule is not None else ""
        create_ticket = bool(project_id) and (rule.mode == "ticket" if rule is not None else True)
        idem = f"msg:{msg.platform}:{msg.chat_id}:{target_msg_id}" if target_msg_id else None

        res = self.service.submit_intake(
            auth,
            source=msg.platform,
            text=target_text,
            project_id=project_id,
            create_ticket=create_ticket,
            labels=labels,
            task_type=task_type,
            idempotency_key=idem,
        )
        ticket_key = str(res["idea"].get("ticket_key") or "").strip()
        if ticket_key and target_msg_id:
            self.service.store.record_chat_message(
                platform=msg.platform,
                chat_id=msg.chat_id,
                message_id=target_msg_id,
                text=target_text,
                author=msg.sender_name or msg.user_id,
                project_ids=[project_id] if project_id else (),
                task_key=ticket_key,
                is_resolution_hint=is_resolution_hint(target_text),
            )
            self.service.store.link_chat_message_to_task(
                platform=msg.platform,
                chat_id=msg.chat_id,
                message_id=target_msg_id,
                project_id=project_id,
                task_key=ticket_key,
            )
        ref = ticket_key or res["idea"]["idea_id"][:8]
        if rule is not None:
            reply_text = rule.reply_template.format(
                ref=ref, ticket=ref, project=project_id or "inbox", channel=rule.id
            )
        else:
            reply_text = f"Accepted ({ref})."
        return OutgoingReply(text=reply_text, reply_to_message_id=target_msg_id)

    def _handle_callback(self, auth: AuthContext, data: str, idem: str | None) -> OutgoingReply:
        if ":" not in data:
            return OutgoingReply(text="Invalid action.")
        action, target_id = data.split(":", 1)
        try:
            if action == "approve":
                res = self.service.decide_approval(auth, target_id, decision="approved", idempotency_key=idem)
                return OutgoingReply(text=f"Approval {res['approval']['approval_id']} -> approved.")
            if action == "reject":
                res = self.service.decide_approval(auth, target_id, decision="rejected", idempotency_key=idem)
                return OutgoingReply(text=f"Approval {res['approval']['approval_id']} -> rejected.")
            if action == "merge_ask":
                pre = self.service.merge_run_prs(auth, target_id, confirm=False)
                order_txt = " -> ".join(pre.get("order") or [])
                repo_lines: list[str] = []
                for alias in pre.get("order") or []:
                    info = (pre.get("repos") or {}).get(alias) or {}
                    st = info.get("state", "?")
                    url = info.get("url", "")
                    repo_lines.append(f"- {alias} ({st}): {url}")
                if not pre.get("ready"):
                    blockers = "\n".join(f"- {b}" for b in (pre.get("blockers") or []))
                    return OutgoingReply(
                        text=(
                            f"Мердж {pre.get('task_key', target_id)} заблокирован проверкой:\n"
                            f"{blockers}\n\n"
                            + "\n".join(repo_lines)
                        )
                    )
                return OutgoingReply(
                    text=(
                        f"Подтвердить мердж {pre.get('project_id')}/{pre.get('task_key')}?\n"
                        f"Порядок: {order_txt}\n"
                        + "\n".join(repo_lines)
                        + "\nВсе проверки конфликтов и статусов PR пройдены."
                    ),
                    buttons=(
                        ("✅ Подтвердить мердж", f"merge_confirm:{target_id}"),
                        ("❌ Отмена", f"merge_cancel:{target_id}"),
                    ),
                )
            if action == "merge_confirm":
                mres = self.service.merge_run_prs(auth, target_id, confirm=True, idempotency_key=idem)
                if not mres.get("merged"):
                    blockers = "; ".join(mres.get("blockers") or ["unknown error"])
                    return OutgoingReply(text=f"Мердж {mres.get('task_key', target_id)} остановлен: {blockers}")
                res_lines = [
                    f"- {alias}: {(mres.get('results') or {}).get(alias, {}).get('status', 'merged')}"
                    for alias in (mres.get("order") or [])
                ]
                unblocked = ((mres.get("post_merge") or {}).get("unblocked") or [])
                extra = f"\nРазблокированы зависимые задачи: {', '.join(unblocked)}" if unblocked else ""
                return OutgoingReply(
                    text=f"PR по {mres.get('project_id')}/{mres.get('task_key')} смерджены:\n" + "\n".join(res_lines) + extra
                )
            if action == "merge_cancel":
                return OutgoingReply(text="Мердж отменён.")
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(text=f"Error: {redact_text(str(exc))}")
        return OutgoingReply(text="Unsupported action.")
