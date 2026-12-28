"""Plain-language summaries for runs, approvals, notifications, and board comments."""
from __future__ import annotations

import re
from typing import Any

_WS_RE = re.compile(r"\s+")

_STATUS_LABELS: dict[str, str] = {
    "running": "В работе",
    "pr_conflict": "В работе",
    "queued": "В очереди",
    "approved": "В очереди",
    "paused": "В очереди",
    "published": "На мердж",
    "awaiting_approval": "На мердж",
    "in_review": "На мердж",
    "merged": "Готово",
    "already_done": "Готово",
    "closed_externally": "Готово",
    "skipped_type": "Готово",
    "obsolete": "Готово",
    "failed": "Ошибка",
    "blocked": "Ошибка",
    "rejected": "Ошибка",
    "needs_info": "Ошибка",
    "needs_human": "Ошибка",
    "not_reproducible": "Ошибка",
    "budget_exhausted": "Ошибка",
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
            f"Write all human-facing explanation fields (cause, summary, rationale, findings) "
            f"strictly in {lang} using plain, concise language understandable without reading the diff. "
        )
    return (
        "Write all human-facing explanation fields (cause, summary, rationale, findings) "
        "in the same language as the task ticket, using plain, concise language understandable without reading the diff. "
    )


def _clean_text(text: Any) -> str:
    raw = str(text or "").strip()
    return _WS_RE.sub(" ", raw) if raw else ""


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
    """Build a readable human summary stored on published runs and board comments."""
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
    """Render an approval row into plain-language lines for Telegram/Web/Herdr."""
    kind = str(approval.get("kind") or "")
    raw_payload = approval.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    task_key = str(payload.get("task_key") or "").strip()
    task_title = _clean_text(payload.get("task_title") or "")
    lines: list[str] = []

    if task_key and task_title:
        lines.append(f"Задача: {task_key} — {task_title}")
    elif task_key:
        lines.append(f"Задача: {task_key}")
    elif task_title:
        lines.append(f"Задача: {task_title}")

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

    summary = _clean_text(payload.get("summary") or payload.get("message"))
    if summary:
        lines.append(f"Суть: {summary}")
    lines.append("Нужно: подтвердить или отклонить действие.")
    return "\n".join(lines)


def format_run_summary(run: dict[str, Any]) -> str:
    """Render a run row into a clean plain-language Russian summary."""
    status = str(run.get("status") or "")
    raw_summary = str(run.get("summary") or "").strip()
    branch = str(run.get("branch") or "").strip()

    if raw_summary.startswith(("Задача:", "Причина:", "Что исправлено:", "[Автосмерджено]")):
        return raw_summary

    label = _STATUS_LABELS.get(status, status or "статус неизвестен")
    cleaned = _clean_text(raw_summary)
    if status == "published":
        parts = [f"{label}: {branch}" if branch else label]
        if cleaned and not cleaned.startswith("Published "):
            parts.append(cleaned)
        else:
            parts.append("Офлайн-проверки и ревью пройдены.")
        return "\n".join(parts)

    return f"{label}. {cleaned}" if cleaned else label
