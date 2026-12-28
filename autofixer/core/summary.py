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


def _clean_text(text: Any, max_len: int = 240) -> str:
    raw = redact_text(str(text or "")).strip()
    if not raw:
        return ""
    flat = _WS_RE.sub(" ", raw)
    if len(flat) <= max_len:
        return flat
    cut = flat[:max_len].rsplit(" ", 1)[0].rstrip(".,;:- ")
    return (cut or flat[:max_len]) + "…"


def _short_sentences(text: Any, max_sentences: int = 2, max_len: int = 260) -> str:
    cleaned = _clean_text(text, max_len=max_len * 2)
    if not cleaned:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", cleaned)
    picked = " ".join(parts[:max_sentences]).strip()
    return _clean_text(picked, max_len=max_len)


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
    """Build a concise human-readable summary stored on published runs and board comments."""
    lines: list[str] = []
    title = _clean_text(task_title, 140)
    if title:
        lines.append(f"Задача: {title}")
    cause_short = _short_sentences(cause, max_sentences=2, max_len=220)
    if cause_short:
        lines.append(f"Причина: {cause_short}")
    fix_short = _short_sentences(fix_summary or review_summary, max_sentences=2, max_len=260)
    if fix_short:
        lines.append(f"Что исправлено: {fix_short}")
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
    """Render an approval row into 3-4 short plain-language lines for Telegram/Web/Herdr."""
    kind = str(approval.get("kind") or "")
    raw_payload = approval.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    task_key = str(payload.get("task_key") or "").strip()
    task_title = _clean_text(payload.get("task_title") or "", 140)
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
        cause = _short_sentences(analysis.get("cause"), max_sentences=2, max_len=220)
        plan_txt = _short_sentences(plan.get("plan"), max_sentences=2, max_len=260)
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
        fix_txt = _short_sentences(payload.get("summary") or payload.get("cause"), max_sentences=2, max_len=220)
        if fix_txt:
            lines.append(f"Что меняется: {fix_txt}")
        shown = ", ".join(risk_paths[:4])
        if len(risk_paths) > 4:
            shown += f" (+{len(risk_paths) - 4})"
        lines.append(f"Почему нужен аппрув: затронуты чувствительные файлы ({shown or 'из списка риска'}).")
        lines.append("Нужно: подтвердить изменение чувствительных файлов.")
        return "\n".join(lines)

    if kind == "mcp_capability_needed":
        caps = [_clean_text(c, 120) for c in (payload.get("missing_mcp_capabilities") or []) if str(c).strip()]
        ctx = _short_sentences(payload.get("summary"), max_sentences=2, max_len=200)
        if caps:
            lines.append("Не хватает read-only доступа (MCP): " + "; ".join(caps[:3]) + (f" (+{len(caps) - 3})" if len(caps) > 3 else ""))
        if ctx:
            lines.append(f"Зачем: {ctx}")
        lines.append("Нужно: подтвердить создание отдельной задачи на расширение read-only MCP.")
        return "\n".join(lines)

    if kind == "plan_review_rejected":
        flags = [_clean_text(f, 140) for f in (payload.get("policy_flags") or payload.get("findings") or []) if str(f).strip()]
        ctx = _short_sentences(payload.get("summary"), max_sentences=2, max_len=220)
        if ctx:
            lines.append(f"Причина остановки: {ctx}")
        if flags:
            lines.append("Замечания: " + "; ".join(flags[:3]) + (f" (+{len(flags) - 3})" if len(flags) > 3 else ""))
        lines.append("Нужно: проверить план и решить, можно ли продолжать правку кода.")
        return "\n".join(lines)

    if kind == "audit_confirm":
        raw_audit = payload.get("audit")
        audit: dict[str, Any] = raw_audit if isinstance(raw_audit, dict) else {}
        rationale = _short_sentences(audit.get("rationale") or payload.get("summary"), max_sentences=2, max_len=240)
        if rationale:
            lines.append(f"Итог проверки: {rationale}")
        lines.append("Нужно: подтвердить, актуальна ли задача для работы.")
        return "\n".join(lines)

    if kind == "intake_routing":
        raw_cls = payload.get("classification")
        cls_map: dict[str, Any] = raw_cls if isinstance(raw_cls, dict) else {}
        suggested = str(payload.get("suggested_project_id") or "").strip()
        rationale = _short_sentences(cls_map.get("rationale"), max_sentences=2, max_len=200)
        snippet = _short_sentences(payload.get("text"), max_sentences=2, max_len=160)
        if snippet:
            lines.append(f"Запрос: {snippet}")
        if suggested:
            lines.append(f"Предложен проект: {suggested}")
        if rationale:
            lines.append(f"Анализ: {rationale}")
        lines.append("Нужно: выбрать проект для создания тикета или оставить как идею в инбоксе.")
        return "\n".join(lines)

    # Generic fallback (e.g., monitor proposal)
    summary = _short_sentences(payload.get("summary") or payload.get("message") or payload.get("plan"), max_sentences=2, max_len=240)
    if summary:
        lines.append(f"Суть: {summary}")
    lines.append("Нужно: подтвердить или отклонить действие.")
    return "\n".join(lines)


def format_run_summary(run: dict[str, Any]) -> str:
    """Render a run row into a clean plain-language Russian summary."""
    status = str(run.get("status") or "")
    raw_summary = redact_text(str(run.get("summary") or "")).strip()
    branch = str(run.get("branch") or "").strip()

    # If the run already has a structured multi-line human summary, keep it concise.
    if raw_summary.startswith(("Задача:", "Причина:", "Что исправлено:")):
        return raw_summary[:600]

    label = _STATUS_LABELS.get(status, status or "статус неизвестен")
    cleaned = _short_sentences(raw_summary, max_sentences=2, max_len=240)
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
