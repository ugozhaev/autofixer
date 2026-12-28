"""Plain-language Russian summaries for approvals, runs, notifications, and board comments."""
from __future__ import annotations

import re
from typing import Any

from .security import redact_text

_WS_RE = re.compile(r"\s+")

_KIND_LABELS: dict[str, str] = {
    "feature_plan": "План новой фичи",
    "risk_path": "Правка чувствительных файлов",
    "mcp_capability_needed": "Расширение read-only MCP",
    "plan_review_rejected": "План отклонён проверкой безопасности/политики",
    "audit_confirm": "Проверка актуальности задачи",
    "proposal": "Предложение по логам",
    "covered_by_open_pr": "Уже решается в открытом PR",
    "open_pr_overlap": "Пересечение файлов с открытым PR",
    "duplicate_of": "Дубликат задачи в работе",
    "resolved_in_chat": "Уже решено по сообщениям в чате",
    "intake_routing": "Выбор проекта для обращения",
}

_STATUS_LABELS: dict[str, str] = {
    "published": "Готова ветка",
    "awaiting_approval": "Ждёт одобрения",
    "approved": "Одобрено",
    "rejected": "Отклонено",
    "running": "В работе",
    "failed": "Не удалось исправить",
    "not_reproducible": "Ошибка не воспроизвелась",
    "already_done": "Уже исправлено",
    "paused": "На паузе",
    "pr_conflict": "Конфликт PR (на авторазрешении)",
    "budget_exhausted": "Достигнут лимит бюджета",
}


_LANG_NAMES: dict[str, str] = {
    "ru": "Russian",
    "en": "English",
    "es": "Spanish",
    "de": "German",
    "fr": "French",
    "zh": "Chinese",
}


def language_instruction(report_language: str = "") -> str:
    """Return a concise prompt instruction controlling human-facing output language."""
    code = (report_language or "").strip().lower()
    if code:
        lang = _LANG_NAMES.get(code, report_language.strip())
        return (
            f"Write all human-facing explanation fields (cause, plan, summary, rationale, findings) "
            f"strictly in {lang} using plain, concise language understandable without reading the diff. "
        )
    return (
        "Write all human-facing explanation fields (cause, plan, summary, rationale, findings) "
        "in the same language as the task ticket, using plain, concise language understandable without reading the diff. "
    )


def _clean_text(text: Any) -> str:
    raw = redact_text(str(text or "")).strip()
    if not raw:
        return ""
    return _WS_RE.sub(" ", raw)


_CONDENSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["text"],
    "properties": {
        "text": {"type": "string"},
    },
}


def condense_human_text(
    text: Any,
    *,
    router: Any = None,
    profile: Any = None,
    run_id: str = "",
    purpose: str = "summary",
    min_chars_to_condense: int = 600,
) -> tuple[str, int, float]:
    """Condense overly long human-facing text via the lightweight triage model; never hard-truncates."""
    cleaned = _clean_text(text)
    if not cleaned or router is None or profile is None or len(cleaned) <= min_chars_to_condense:
        return cleaned, 0, 0.0
    lang = getattr(getattr(profile, "autonomy", None), "report_language", "") or ""
    prompt = (
        f"Rewrite the following {purpose} into 1-3 short, clear, complete sentences that preserve all concrete facts, "
        "file names, root cause, and outcome without cutting off mid-thought. "
        + language_instruction(lang)
        + "Return ONLY JSON matching the schema.\nTEXT\n"
        + cleaned
    )

    def _parse(res: Any, cost: float) -> tuple[bool, tuple[str, int, float]]:
        out = _clean_text(res.reply.get("text"))
        if not out:
            return False, (cleaned, int(res.total_tokens), float(cost))
        return True, (out, int(res.total_tokens), float(cost))

    try:
        return router.invoke_triage(
            policy=profile.models,
            project_id=profile.id,
            run_id=run_id or "summary",
            budget_policy=profile.budgets,
            prompt=prompt,
            schema=_CONDENSE_SCHEMA,
            parse=_parse,
            allow_project_paused=True,
        )
    except Exception:
        return cleaned, 0, 0.0


def build_published_summary(
    *,
    task_title: str = "",
    cause: str = "",
    fix_summary: str = "",
    review_summary: str = "",
    branch: str = "",
    repo_count: int = 0,
    file_count: int = 0,
    pr_urls: dict[str, str] | None = None,
) -> str:
    """Build a readable human summary stored on published runs and board comments without mid-sentence cuts."""
    lines: list[str] = []
    title = _clean_text(task_title)
    if title:
        lines.append(f"Задача: {title}")
    cause_clean = _clean_text(cause)
    if cause_clean:
        lines.append(f"Причина: {cause_clean}")
    fix_clean = _clean_text(fix_summary or review_summary)
    if fix_clean:
        lines.append(f"Что исправлено: {fix_clean}")
    scope_bits: list[str] = []
    if branch:
        scope_bits.append(f"ветка {branch}")
    if repo_count:
        scope_bits.append(f"репо: {repo_count}")
    if file_count:
        scope_bits.append(f"файлов: {file_count}")
    scope_txt = f" ({', '.join(scope_bits)})" if scope_bits else ""
    lines.append(f"Проверка: офлайн-тесты и ревью пройдены{scope_txt}.")
    if pr_urls:
        lines.append("PR:")
        for alias, url in sorted(pr_urls.items()):
            lines.append(f"- {alias}: {url}")
    return "\n".join(lines)


def format_approval_summary(approval: dict[str, Any]) -> str:
    """Render an approval row into clear plain-language lines for Telegram/Web/Herdr without cutting text."""
    kind = str(approval.get("kind") or "")
    raw_payload = approval.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    task_key = str(payload.get("task_key") or "").strip()
    task_title = _clean_text(payload.get("task_title") or "")
    lines: list[str] = []

    if task_key and task_title:
        lines.append(f"Задача: {task_key} — {task_title}")
    elif task_key:
        lines.append(f"Задача: {task_key} ({_KIND_LABELS.get(kind, kind or 'запрос')})")
    elif task_title:
        lines.append(f"Задача: {task_title}")

    if kind == "feature_plan":
        raw_analysis = payload.get("analysis")
        analysis: dict[str, Any] = raw_analysis if isinstance(raw_analysis, dict) else {}
        raw_plan = payload.get("plan")
        plan: dict[str, Any] = raw_plan if isinstance(raw_plan, dict) else {}
        cause = _clean_text(analysis.get("cause"))
        plan_txt = _clean_text(plan.get("plan"))
        paths = plan.get("paths") if isinstance(plan.get("paths"), list) else []
        if cause:
            lines.append(f"Суть: {cause}")
        if plan_txt:
            lines.append(f"План: {plan_txt}")
        if paths:
            lines.append(f"Затронет файлов: {len(paths)}.")
        else:
            lines.append("Внимание: файлы не выбраны (возможно, правки вне разрешённых путей профиля).")
        lines.append("Нужно: подтвердить план, чтобы агент перешёл к правке кода.")
        return "\n".join(lines)

    if kind == "risk_path":
        risk_paths = [str(p) for p in (payload.get("risk_paths") or []) if str(p).strip()]
        fix_txt = _clean_text(payload.get("summary") or payload.get("cause"))
        if fix_txt:
            lines.append(f"Что меняется: {fix_txt}")
        shown = ", ".join(risk_paths)
        lines.append(f"Почему нужен аппрув: затронуты чувствительные файлы ({shown or 'из списка риска'}).")
        lines.append("Нужно: подтвердить изменение чувствительных файлов.")
        return "\n".join(lines)

    if kind == "mcp_capability_needed":
        caps = [_clean_text(c) for c in (payload.get("missing_mcp_capabilities") or []) if str(c).strip()]
        ctx = _clean_text(payload.get("summary"))
        if caps:
            lines.append("Не хватает read-only доступа (MCP): " + "; ".join(caps))
        if ctx:
            lines.append(f"Зачем: {ctx}")
        lines.append("Нужно: подтвердить создание отдельной задачи на расширение read-only MCP.")
        return "\n".join(lines)

    if kind == "plan_review_rejected":
        flags = [_clean_text(f) for f in (payload.get("policy_flags") or payload.get("findings") or []) if str(f).strip()]
        ctx = _clean_text(payload.get("summary"))
        if ctx:
            lines.append(f"Причина остановки: {ctx}")
        if flags:
            lines.append("Замечания: " + "; ".join(flags))
        lines.append("Нужно: проверить план и решить, можно ли продолжать правку кода.")
        return "\n".join(lines)

    if kind == "audit_confirm":
        raw_audit = payload.get("audit")
        audit: dict[str, Any] = raw_audit if isinstance(raw_audit, dict) else {}
        rationale = _clean_text(audit.get("rationale") or payload.get("summary"))
        if rationale:
            lines.append(f"Итог проверки: {rationale}")
        lines.append("Нужно: подтвердить, актуальна ли задача для работы.")
        return "\n".join(lines)

    if kind == "intake_routing":
        raw_cls = payload.get("classification")
        cls_map: dict[str, Any] = raw_cls if isinstance(raw_cls, dict) else {}
        suggested = str(payload.get("suggested_project_id") or "").strip()
        rationale = _clean_text(cls_map.get("rationale"))
        snippet = _clean_text(payload.get("text"))
        if snippet:
            lines.append(f"Запрос: {snippet}")
        if suggested:
            lines.append(f"Предложен проект: {suggested}")
        if rationale:
            lines.append(f"Анализ: {rationale}")
        lines.append("Нужно: выбрать проект для создания тикета или оставить как идею в инбоксе.")
        return "\n".join(lines)

    if kind == "covered_by_open_pr":
        pr_repo = str(payload.get("pr_repo") or "").strip()
        pr_num = payload.get("pr_number")
        pr_url = str(payload.get("pr_url") or "").strip()
        pr_ref = f"{pr_repo} #{pr_num}".strip() if pr_repo and pr_num else (pr_url or "внешний PR")
        if pr_url and pr_url not in pr_ref:
            lines.append(f"Открытый PR: {pr_ref} ({pr_url})")
        else:
            lines.append(f"Открытый PR: {pr_ref}")
        reason = _clean_text(payload.get("reason"))
        if reason:
            lines.append(f"Почему совпадает: {reason}")
        lines.append(
            "Действия: «Отклонить» — не делать дубль и ждать мерджа PR (после мерджа супервизор закроет этот запрос сам); "
            "«Одобрить» — проигнорировать PR и всё равно запустить фикс."
        )
        return "\n".join(lines)

    if kind == "open_pr_overlap":
        pr_repo = str(payload.get("pr_repo") or "").strip()
        pr_num = payload.get("pr_number")
        pr_url = str(payload.get("pr_url") or "").strip()
        pr_author = _clean_text(payload.get("pr_author"))
        pr_branch = _clean_text(payload.get("pr_branch"))
        meta_bits = [b for b in (pr_author, f"ветка {pr_branch}" if pr_branch else "") if b]
        meta_txt = f" ({', '.join(meta_bits)})" if meta_bits else ""
        lines.append(f"Открытый PR: {pr_repo} #{pr_num}{meta_txt}: {pr_url}".strip())
        files = [str(f) for f in (payload.get("overlapping_files") or []) if str(f).strip()]
        if files:
            lines.append("Общие файлы: " + ", ".join(files))
        lines.append(
            "Действия: «Отклонить» — ждать мерджа PR, чтобы не плодить конфликты; "
            "«Одобрить» — продолжить правку этих же файлов параллельно."
        )
        return "\n".join(lines)

    if kind == "duplicate_of":
        primary_key = str(payload.get("primary_task_key") or "").strip()
        primary_status = str(payload.get("primary_status") or "").strip()
        lines.append(f"Связанная задача: {primary_key}" + (f" ({primary_status})" if primary_status else ""))
        pr_urls = payload.get("primary_pr_urls") if isinstance(payload.get("primary_pr_urls"), dict) else {}
        if pr_urls:
            lines.append("PR: " + "; ".join(f"{a}: {u}" for a, u in sorted(pr_urls.items())))
        lines.append(
            "Действия: «Отклонить» — ждать завершения связанной задачи; "
            "«Одобрить» — запустить отдельный фикс независимо."
        )
        return "\n".join(lines)

    if kind == "resolved_in_chat":
        author = _clean_text(payload.get("author"))
        snippet = _clean_text(payload.get("snippet"))
        reason = _clean_text(payload.get("reason"))
        if snippet:
            lines.append(f"Сообщение в чате" + (f" ({author})" if author else "") + f": «{snippet}»")
        if reason:
            lines.append(f"Вывод: {reason}")
        lines.append(
            "Действия: «Отклонить» — не запускать фикс (вопрос уже решён); "
            "«Одобрить» — проигнорировать сообщение в чате и всё равно запустить фикс."
        )
        return "\n".join(lines)

    # Generic fallback (e.g., monitor proposal)
    summary = _clean_text(payload.get("summary") or payload.get("message") or payload.get("plan"))
    if summary:
        lines.append(f"Суть: {summary}")
    lines.append("Нужно: подтвердить или отклонить действие.")
    return "\n".join(lines)


def format_run_summary(run: dict[str, Any]) -> str:
    """Render a run row into a clean plain-language Russian summary without truncating content."""
    status = str(run.get("status") or "")
    raw_summary = redact_text(str(run.get("summary") or "")).strip()
    branch = str(run.get("branch") or "").strip()

    # Preserve structured multi-line summaries (including PR links) in full.
    if raw_summary.startswith(("Задача:", "Причина:", "Что исправлено:")):
        return raw_summary

    label = _STATUS_LABELS.get(status, status or "статус неизвестен")
    cleaned = _clean_text(raw_summary)
    if status == "published":
        parts = [f"{label}: {branch}" if branch else label]
        if cleaned and not cleaned.startswith("Published "):
            parts.append(cleaned)
        else:
            parts.append("Офлайн-проверки и ревью пройдены; детали доступны по кнопке Diff.")
        return "\n".join(parts)

    if cleaned:
        return f"{label}. {cleaned}"
    return label
