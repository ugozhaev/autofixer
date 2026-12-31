"""Messenger gateway base with strict allowlist auth, channel watch rules, and ControlService dispatch."""
from dataclasses import dataclass
from typing import Any
import urllib.parse

from ..control.service import AuthContext, ControlService, ForbiddenError, NotFoundError
from ..core.security import redact_text
from ..workflows.sprints import format_sprint_summary_text
from .channels import ChannelMatcher, ChatChannelRule, is_resolution_hint


def validate_https_webapp_url(url: str) -> str:
    """Return a clean https:// URL for Telegram Mini App buttons, or empty string if unsafe/invalid."""
    raw = str(url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return ""
    return raw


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
    reply_to_is_bot: bool = False
    forwarded: bool = False


@dataclass(frozen=True)
class OutgoingReply:
    text: str
    reply_to_message_id: str = ""
    buttons: tuple[tuple[str, str], ...] = ()
    webapp_buttons: tuple[tuple[str, str], ...] = ()


class MessengerGateway:
    """Enforces sender allowlists, intake-only channel isolation, and routes all actions via ControlService."""

    def __init__(
        self,
        service: ControlService,
        *,
        allowed_user_ids: set[str],
        allowed_chat_ids: set[str] | None = None,
        channel_matcher: ChannelMatcher | None = None,
        webapp_url: str = "",
    ):
        self.service = service
        self.allowed_user_ids = {str(u) for u in allowed_user_ids}
        self.allowed_chat_ids = {str(c) for c in allowed_chat_ids} if allowed_chat_ids is not None else None
        self.channel_matcher = channel_matcher
        self.webapp_url = validate_https_webapp_url(webapp_url)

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
            if self.service.profiles:
                res = self.service.submit_intake(
                    auth,
                    source=msg.platform,
                    text=text,
                    project_id="",
                    create_ticket=True,
                    auto_intent=True,
                    idempotency_key=idem,
                )
                return self._format_intake_reply(res)
            res = self.service.submit_intake(
                auth, source=msg.platform, text=text, create_ticket=False, idempotency_key=idem
            )
            return OutgoingReply(
                text=f"Сохранено как идея в инбокс ({res['idea']['idea_id'][:8]})."
            )
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(text=f"Ошибка: {redact_text(str(exc))}")

    def _format_intake_reply(self, res: dict, *, reply_to_message_id: str = "") -> OutgoingReply:
        action = str(res.get("action") or "")
        raw_cls = res.get("classification")
        cls: dict[str, Any] = raw_cls if isinstance(raw_cls, dict) else {}
        rationale = str(cls.get("rationale") or "").strip()
        project_id = str(res.get("project_id") or (res.get("idea") or {}).get("project_id") or "").strip()
        ticket_key = str(res.get("ticket_key") or (res.get("idea") or {}).get("ticket_key") or "").strip()
        ticket_url = str(res.get("ticket_url") or "").strip()
        idea_id = str((res.get("idea") or {}).get("idea_id") or "")

        if action == "ticket_created" or ticket_key:
            lines = [f"Создан тикет {ticket_key} в проекте {project_id or 'не указан'}."]
            if ticket_url:
                lines.append(f"Ссылка: {ticket_url}")
            if rationale:
                lines.append(f"Анализ: {rationale}")
            return OutgoingReply(text="\n".join(lines), reply_to_message_id=reply_to_message_id)

        if action == "needs_clarification":
            ap_id = str(res.get("pending_approval_id") or "")
            raw_cands = res.get("candidates")
            candidates: list[Any] = raw_cands if isinstance(raw_cands, list) else []
            conf = cls.get("confidence")
            lines = ["Уточни, куда положить запрос:"]
            if project_id:
                pct = f" ({int(float(conf) * 100)}%)" if isinstance(conf, (int, float)) and conf > 0 else ""
                lines.append(f"Предположение: {project_id}{pct}")
            if rationale:
                lines.append(f"Анализ: {rationale}")
            buttons: list[tuple[str, str]] = []
            if ap_id:
                for idx, cand in enumerate(candidates[:8]):
                    cid = str(cand.get("id") or "").strip()
                    if cid:
                        buttons.append((f"📌 {cid}", f"rt:{ap_id}:{idx}"))
                buttons.append(("💡 Оставить как идею", f"reject:{ap_id}"))
            return OutgoingReply(
                text="\n".join(lines),
                reply_to_message_id=reply_to_message_id,
                buttons=tuple(buttons),
            )

        lines = [f"Сохранено как идея в инбокс ({idea_id[:8]})."]
        if project_id:
            lines[0] = f"Сохранено как идея в инбокс ({idea_id[:8]}, проект: {project_id})."
        if rationale:
            lines.append(f"Анализ: {rationale}")
        return OutgoingReply(text="\n".join(lines), reply_to_message_id=reply_to_message_id)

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

        # Do not auto-create tickets from replies to bot messages (explicit /intake still works).
        if msg.reply_to_is_bot:
            return None

        # Do not spawn a duplicate bug ticket when someone replies with a resolution update inside a tracked thread.
        if linked_thread_task and hint:
            return None

        is_admin = self.is_admin(msg.user_id)
        eligible = [r for r in chat_rules if r.allow_any_sender or is_admin]
        if not eligible:
            return None

        recent_messages = self.service.store.list_recent_chat_messages(
            platform=msg.platform,
            chat_id=msg.chat_id,
            exclude_message_id=msg.message_id,
            limit=4,
        )
        msg_context = {
            "author": msg.sender_name or msg.user_id,
            "reply_to_text": msg.reply_to_text,
            "reply_to_message_id": msg.reply_to_message_id,
            "linked_thread_task": linked_thread_task,
            "recent_messages": recent_messages,
        }
        res = self.channel_matcher.match_rules(eligible, text, context=msg_context)
        if not res.matched or res.rule is None:
            return None
        matched_rule = res.rule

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
                wb = (("🚀 Открыть панель", self.webapp_url),) if self.webapp_url else ()
                return OutgoingReply(
                    text=(
                        "Autofixer Bot ready.\n"
                        "/app — открыть панель управления (Mini App)\n"
                        "/status — статус проектов и бюджетов\n"
                        "/model [tier | reviewer <tier> | project <tier> | reset] — текущие модели и переключение на лету\n"
                        "/sprint [project] — статус активного спринта\n"
                        "/pause [project] | /resume [project] — пауза/запуск\n"
                        "/approve <id> | /reject <id> — подтверждение шага\n"
                        "/idea <текст> — сохранить идею в инбокс\n"
                        "/task <текст> — проанализировать и создать тикет\n"
                        "/intake — забрать сообщение из реплая в тикет (через анализ)\n"
                        "Либо просто напишите текст в личку — бот определит проект и тип (тикет или идея).\n"
                        "/chatid — показать ID этого чата"
                    ),
                    webapp_buttons=wb,
                )
            if cmd in ("/app", "/panel"):
                if not self.webapp_url:
                    return OutgoingReply(
                        text="Mini App не настроен: укажите HTTPS-адрес в AUTOFIXER_TELEGRAM_WEBAPP_URL и перезапустите бота."
                    )
                return OutgoingReply(
                    text="Откройте панель управления Autofixer:",
                    webapp_buttons=(("🚀 Открыть панель Autofixer", self.webapp_url),),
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
            if cmd == "/model":
                toks = text.split()
                if len(toks) == 1:
                    info = self.service.get_models(auth)
                    tiers_s = ", ".join(t["name"] for t in info.get("tiers") or []) or "(нет)"
                    gov = info.get("global_override") or {}
                    lines = [
                        f"Глобальный override: {gov or 'нет'}",
                        f"Доступные тиры: {tiers_s}",
                    ]
                    for pid, pm in sorted((info.get("projects") or {}).items()):
                        lines.append(f"• {pid}: worker={pm.get('worker')} | reviewer={pm.get('reviewer')}")
                    return OutgoingReply(text="\n".join(lines))
                arg1 = toks[1].strip()
                if arg1 == "reset":
                    target_proj = toks[2].strip() if len(toks) >= 3 else None
                    res = self.service.set_models(auth, project_id=target_proj, reset=True, idempotency_key=idem)
                    return OutgoingReply(text=f"Модели сброшены ({res['scope']}).")
                if arg1 in ("worker", "reviewer", "fast") and len(toks) >= 3:
                    val_tier = toks[2].strip()
                    res = self.service.set_models(
                        auth,
                        worker=val_tier if arg1 == "worker" else None,
                        reviewer=val_tier if arg1 == "reviewer" else None,
                        fast=val_tier if arg1 == "fast" else None,
                        idempotency_key=idem,
                    )
                    return OutgoingReply(text=f"Глобально {arg1} -> {val_tier}.")
                if len(toks) >= 3 and arg1 in self.service.profiles:
                    res = self.service.set_models(auth, project_id=arg1, worker=toks[2].strip(), idempotency_key=idem)
                    return OutgoingReply(text=f"Проект {arg1}: worker -> {toks[2].strip()}.")
                res = self.service.set_models(auth, worker=arg1, idempotency_key=idem)
                return OutgoingReply(text=f"Глобально worker -> {arg1}.")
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
                return self._format_intake_reply(res)
            if cmd == "/task" and len(parts) >= 2:
                rest_after_cmd = text[len(parts[0]) :].strip()
                first_tok = parts[1].strip()
                if len(parts) >= 3 and (
                    (self.service.profiles and first_tok in self.service.profiles)
                    or (not self.service.profiles)
                ):
                    project_id, body = first_tok, parts[2]
                else:
                    project_id, body = "", rest_after_cmd
                res = self.service.submit_intake(
                    auth,
                    source=msg.platform,
                    text=body,
                    project_id=project_id,
                    create_ticket=True,
                    auto_intent=False,
                    idempotency_key=idem,
                )
                return self._format_intake_reply(res)
            if cmd == "/intake":
                return self._handle_intake_command(auth, msg, parts)
            return None
        except (ForbiddenError, NotFoundError, ValueError) as exc:
            return OutgoingReply(text=f"Error: {redact_text(str(exc))}")

    def _handle_intake_command(self, auth: AuthContext, msg: IncomingMessage, parts: list[str]) -> OutgoingReply:
        first_arg = parts[1].strip() if len(parts) > 1 else ""
        has_explicit_proj = bool(first_arg) and (
            (self.service.profiles and first_arg in self.service.profiles)
            or (not self.service.profiles and bool(msg.reply_to_text.strip() or len(parts) >= 3))
        )
        explicit_project = first_arg if has_explicit_proj else ""
        target_text = msg.reply_to_text.strip()
        target_msg_id = msg.reply_to_message_id or msg.message_id
        if not target_text:
            if has_explicit_proj and len(parts) >= 3:
                target_text = parts[2].strip()
            elif not has_explicit_proj and len(parts) >= 2:
                target_text = msg.text.strip()[len(parts[0]) :].strip()
            else:
                return OutgoingReply(
                    text="Ответьте на сообщение командой /intake или напишите /intake <текст>.",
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
        use_auto = (not project_id) and bool(self.service.profiles)
        create_ticket = use_auto or (bool(project_id) and (rule.mode == "ticket" if rule is not None else True))
        idem = f"msg:{msg.platform}:{msg.chat_id}:{target_msg_id}" if target_msg_id else None

        res = self.service.submit_intake(
            auth,
            source=msg.platform,
            text=target_text,
            project_id=project_id,
            create_ticket=create_ticket,
            auto_intent=use_auto,
            labels=labels,
            task_type=task_type,
            idempotency_key=idem,
        )
        resolved_pid = str(res.get("project_id") or project_id).strip()
        ticket_key = str(res.get("ticket_key") or res["idea"].get("ticket_key") or "").strip()
        if ticket_key and target_msg_id:
            self.service.store.record_chat_message(
                platform=msg.platform,
                chat_id=msg.chat_id,
                message_id=target_msg_id,
                text=target_text,
                author=msg.sender_name or msg.user_id,
                project_ids=[resolved_pid] if resolved_pid else (),
                task_key=ticket_key,
                is_resolution_hint=is_resolution_hint(target_text),
            )
            self.service.store.link_chat_message_to_task(
                platform=msg.platform,
                chat_id=msg.chat_id,
                message_id=target_msg_id,
                project_id=resolved_pid,
                task_key=ticket_key,
            )
        if rule is not None and not use_auto:
            ref = ticket_key or res["idea"]["idea_id"][:8]
            reply_text = rule.reply_template.format(
                ref=ref, ticket=ref, project=resolved_pid or "inbox", channel=rule.id
            )
            return OutgoingReply(text=reply_text, reply_to_message_id=target_msg_id)
        return self._format_intake_reply(res, reply_to_message_id=target_msg_id)

    def _handle_callback(self, auth: AuthContext, data: str, idem: str | None) -> OutgoingReply:
        if ":" not in data:
            return OutgoingReply(text="Invalid action.")
        action, target_id = data.split(":", 1)
        try:
            if action == "rt":
                if ":" not in target_id:
                    return OutgoingReply(text="Invalid routing action.")
                ap_id, idx_raw = target_id.rsplit(":", 1)
                ap = self.service.store.get_approval(ap_id)
                if ap is None:
                    raise NotFoundError(f"approval not found: {ap_id}")
                candidates = (ap.get("payload") or {}).get("candidates") or []
                idx = int(idx_raw)
                if idx < 0 or idx >= len(candidates):
                    raise ValueError("invalid project choice")
                chosen_pid = str(candidates[idx].get("id") or "").strip()
                res = self.service.decide_approval(
                    auth, ap_id, decision="approved", project_id=chosen_pid, idempotency_key=idem
                )
                return self._format_intake_reply(res)
            if action == "approve":
                res = self.service.decide_approval(auth, target_id, decision="approved", idempotency_key=idem)
                if res.get("action") == "ticket_created":
                    return self._format_intake_reply(res)
                return OutgoingReply(text=f"Approval {res['approval']['approval_id']} -> approved.")
            if action == "reject":
                res = self.service.decide_approval(auth, target_id, decision="rejected", idempotency_key=idem)
                if res.get("kept_in_inbox"):
                    return OutgoingReply(text="Оставлено как идея в инбоксе (тикет не создавался).")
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
