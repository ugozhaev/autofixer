"""Plain-language summaries for runs, approvals, notifications, and board comments."""
from __future__ import annotations

import html
import re
from typing import Any

from .resilience import classify_error

_WS_RE = re.compile(r"[ \t]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_MD_NOISE_RE = re.compile(r"^\s*#{1,6}\s+", re.MULTILINE)
_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file://[^)]+\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_STATUS_LABELS: dict[str, str] = {
    "unlabeled": "Не размечено",
    "queued": "Не размечено",
    "approved": "Не размечено",
    "paused": "На паузе",
    "held": "Не брать",
    "quarantined": "Карантин публикации",
    "deferred": "Отложено",
    "feature": "Отложено",
    "ready": "В очереди",
    "bug": "В очереди",
    "deferred_infra": "Ожидает сервис",
    "in_progress": "В работе",
    "running": "В работе",
    "in_review": "На ревью",
    "fixing": "На исправлении",
    "pr_conflict": "На исправлении",
    "ready_to_merge": "На мердже",
    "published": "На мердже",
    "awaiting_approval": "На мердже",
    "done": "Готово",
    "merged": "Готово",
    "already_done": "Готово",
    "closed_externally": "Готово",
    "skipped_type": "Готово",
    "obsolete": "Готово",
    "needs_attention": "Требует внимания",
    "failed": "Требует внимания",
    "blocked": "Требует внимания",
    "rejected": "Требует внимания",
    "needs_info": "Требует внимания",
    "needs_human": "Требует внимания",
    "not_reproducible": "Требует внимания",
    "budget_exhausted": "Требует внимания",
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
    """Return a concise prompt instruction controlling human-facing output language and brevity."""
    code = (report_language or "").strip().lower()
    if code:
        lang = _LANG_NAMES.get(code, report_language.strip())
        return (
            f"Write strictly in {lang}. Be very brief: max 2-4 short sentences (under 400 chars total), "
            "plain human words, no walls of text, no long lists of internal class/method names. "
        )
    return (
        "Write in the same language as the task ticket. Be very brief: max 2-4 short sentences (under 400 chars total), "
        "plain human words, no walls of text, no long lists of internal class/method names. "
    )


def _clean_text(text: Any) -> str:
    raw = str(text or "").strip()
    return re.sub(r"\s+", " ", raw) if raw else ""


def _clean_brief(text: Any, *, max_chars: int = 500) -> str:
    """Clean markdown noise while keeping short line breaks, capped to a concise human-readable length."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    raw = _MD_NOISE_RE.sub("", raw)
    raw = _FILE_LINK_RE.sub(r"\1", raw)
    raw = raw.replace("**", "")
    lines = [_WS_RE.sub(" ", ln).strip() for ln in raw.splitlines()]
    cleaned = _BLANK_LINES_RE.sub("\n\n", "\n".join(ln for ln in lines if ln)).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or cleaned[:max_chars]) + "…"


def format_short_error(error: Any, *, max_chars: int = 240) -> str:
    """Extract a clean 1-line human-readable reason from raw exceptions/tracebacks."""
    raw = str(error or "").strip()
    if not raw:
        return ""
    if "Traceback (most recent call last):" in raw:
        tail_lines = [ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith(("File ", "~", "^"))]
        raw = tail_lines[-1] if tail_lines else raw.splitlines()[-1].strip()
    return _clean_text(raw)[:max_chars]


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
    """Build a short, readable human summary stored on published runs and board comments (no duplication)."""
    del task_title
    lines: list[str] = []
    cause_clean = _clean_brief(cause, max_chars=260)
    fix_clean = _clean_brief(fix_summary or review_summary, max_chars=520)

    # Avoid duplicating cause when fix_summary already starts with or contains it.
    if cause_clean and fix_clean:
        c_norm = _clean_text(cause_clean).rstrip("….").lower()[:80]
        f_norm = _clean_text(fix_clean).lower()
        if c_norm and c_norm in f_norm:
            cause_clean = ""

    if cause_clean:
        lines.append(f"Причина: {cause_clean}")
    if fix_clean:
        lines.append(fix_clean if not cause_clean else f"Исправлено: {fix_clean}")

    scope_bits: list[str] = []
    if file_count:
        scope_bits.append(f"файлов: {file_count}")
    if repo_count > 1:
        scope_bits.append(f"репо: {repo_count}")
    if branch:
        scope_bits.append(branch)
    if scope_bits:
        lines.append(f"Проверено ({', '.join(scope_bits)}).")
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


def _compact_structured_summary(raw_summary: str) -> str:
    """Compact old or new structured summaries (deduplicate Задача/Причина/Что исправлено, keep PR links)."""
    prefix = ""
    body = raw_summary.strip()
    if body.startswith("[Автосмерджено]"):
        prefix = "[Автосмерджено] "
        body = body[len("[Автосмерджено]") :].strip()

    pr_lines: list[str] = []
    text_lines: list[str] = []
    cause_text = ""
    in_pr = False
    for ln in body.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s == "PR:":
            in_pr = True
            continue
        if in_pr and s.startswith("- "):
            pr_lines.append(s)
            continue
        if s.startswith("PR (") or s.startswith("PR:"):
            pr_lines.append(f"- {s[3:].strip()}" if s.startswith("PR:") else f"- {s}")
            continue
        in_pr = False
        if s.startswith("Задача:"):
            continue
        if s.startswith("Причина:"):
            cause_text = s[len("Причина:") :].strip()
            continue
        if s.startswith(("Что исправлено:", "Исправлено:")):
            fix_body = s.split(":", 1)[1].strip()
            if cause_text and _clean_text(cause_text).lower()[:60] in _clean_text(fix_body).lower():
                cause_text = ""
            text_lines.append(fix_body)
            continue
        if s.startswith(("Проверка:", "Проверено")):
            text_lines.append(s)
            continue
        text_lines.append(s)

    out: list[str] = []
    if cause_text:
        out.append(f"Причина: {_clean_brief(cause_text, max_chars=220)}")
    main_text = "\n".join(ln for ln in text_lines if not ln.startswith(("Проверка:", "Проверено")))
    if main_text:
        out.append(_clean_brief(main_text, max_chars=460))
    check_line = next((ln for ln in text_lines if ln.startswith(("Проверка:", "Проверено"))), "")
    if check_line:
        out.append(check_line)
    if pr_lines:
        out.append("PR:")
        out.extend(pr_lines[:6])
    joined = "\n".join(out).strip() or _clean_brief(body, max_chars=460)
    return f"{prefix}{joined}".strip()


_WORK_TYPE_LABELS: dict[str, str] = {
    "bug": "Баг",
    "feature": "Фича",
    "chore": "Задача",
    "task": "Задача",
    "research": "Исследование",
    "needs_info": "Уточнение",
    "manual": "Ручная",
    "story": "История",
    "epic": "Эпик",
}


def format_work_type_label(work_type: Any = "", task_type: Any = "") -> str:
    """Return a concise Russian label for the task's work/ticket type (Баг / Фича / Задача / ...)."""
    for raw in (work_type, task_type):
        key = str(raw or "").strip().lower()
        if not key:
            continue
        if key in _WORK_TYPE_LABELS:
            return _WORK_TYPE_LABELS[key]
    return ""


def format_problem_brief(
    title: Any = "",
    description: Any = "",
    *,
    max_title_chars: int = 180,
    max_desc_chars: int = 240,
) -> str:
    """Return concise plain-text lines describing the original task (title + brief original description)."""
    clean_title = _clean_text(html.unescape(_HTML_TAG_RE.sub(" ", str(title or ""))))
    raw_desc = html.unescape(_HTML_TAG_RE.sub(" ", str(description or "")))
    raw_desc = _MD_NOISE_RE.sub("", raw_desc)
    raw_desc = _FILE_LINK_RE.sub(r"\1", raw_desc).replace("**", "")
    clean_desc = _clean_text(raw_desc)
    if "--- Исходное описание ---" in clean_desc:
        clean_desc = clean_desc.split("--- Исходное описание ---", 1)[1].strip()

    def _cap(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
        return (cut or text[:limit]) + "…"

    lines: list[str] = []
    if clean_title:
        lines.append(f"Задача: {_cap(clean_title, max_title_chars)}")
    if clean_desc:
        # Skip description line only if it is verbatim/almost identical to title
        t_norm = clean_title.lower().rstrip(" .!?")
        d_norm = clean_desc.lower().rstrip(" .!?")
        if not t_norm or (d_norm != t_norm and not (len(d_norm) <= len(t_norm) + 8 and t_norm in d_norm)):
            lines.append(f"Описание: {_cap(clean_desc, max_desc_chars)}")
    return "\n".join(lines)


def format_status_reason(
    *,
    simple_status: str = "",
    effective_status: str = "",
    last_run_status: str = "",
    work_type: str = "",
    summary: str = "",
    gate_reason: str = "",
) -> str:
    """Return a concise Russian reason explaining why a task is in done, deferred, ready_to_merge, or needs_attention."""
    ss = (simple_status or "").strip().lower()
    eff = (effective_status or "").strip().lower()
    last = (last_run_status or "").strip().lower()
    wt = (work_type or "").strip().lower()
    sum_low = (summary or "").strip().lower()
    gate = (gate_reason or "").strip()

    if last == "deferred_infra" or eff == "deferred_infra":
        if "базовая ветка обновилась" in sum_low or "base branch drifted" in sum_low:
            return "Обновилась базовая ветка"
        return "Ожидает сервис / VPN"

    if ss == "ready_to_merge" or eff in ("published", "ready_to_merge"):
        g_low = gate.lower()
        if not gate:
            return ""
        if classify_error(text=gate) == "transient_infra":
            return "Ожидает автомерджа (сервис)"
        if "circuit breaker" in g_low:
            return "Авто-мердж на паузе"
        if "require_human_merge_paths" in g_low:
            return "Ручной мердж: чувствительные пути"
        if "migration/deploy" in g_low or "high-risk" in g_low:
            return "Ручной мердж: миграции/деплой"
        if "staging" in g_low:
            return "Не прошла проверка стенда"
        return gate[:80]

    if ss == "done" or eff in ("done", "merged", "already_done", "obsolete", "closed_externally", "skipped_type"):
        if eff == "already_done" or last == "already_done":
            return "Уже реализовано в коде"
        if eff == "obsolete" or last == "obsolete":
            return "Неактуально"
        if eff == "merged" or last == "merged":
            return "PR смерджен"
        if eff == "closed_externally":
            return "Закрыто на доске"
        if eff == "skipped_type" or last == "skipped_type":
            return "Пропущено по типу"
        return "Завершено"

    if ss == "deferred" or eff in ("deferred", "feature", "held"):
        if eff == "held":
            return "Отложено вручную (не брать)"
        if "исключена политикой" in sum_low or "запрещённая тема" in sum_low:
            return "Исключено политикой"
        if wt == "feature":
            return "Отложено: фича"
        if wt == "research":
            return "Отложено: исследование"
        if wt == "manual":
            return "Отложено: ручная задача"
        if wt == "chore":
            return "Отложено: не задача на код"
        return "Отложено после разбора"

    if ss == "needs_attention" or eff in (
        "needs_attention",
        "failed",
        "rejected",
        "needs_info",
        "needs_human",
        "not_reproducible",
        "budget_exhausted",
        "blocked",
        "quarantined",
    ):
        if "стенд:" in sum_low:
            return "Не прошла проверка стенда"
        for code in (eff, last):
            if code == "quarantined":
                return "Карантин публикации (нужен сброс)"
            if code == "budget_exhausted":
                return "Исчерпан бюджет"
            if code == "needs_info":
                return "Недостаточно данных"
            if code == "not_reproducible":
                return "Не воспроизвелось"
            if code == "rejected":
                return "Отклонено"
            if code == "blocked":
                return "Ждёт блокер"
            if code == "needs_human":
                return "Нужен человек"
            if code == "failed":
                return "Ошибка выполнения"
        return "Требует разбора"

    return ""


def build_delivery_status(
    *,
    events: list[dict[str, Any]],
    run_status: str = "",
    simple_status: str = "",
    pr_urls: dict[str, str] | None = None,
    expected_post_merge_windows: tuple[int, ...] = (),
    stage_verify_enabled: bool = False,
    post_merge_enabled: bool = False,
    ui_verify_enabled: bool = False,
    ui_verify_pending: bool = False,
    auto_merge_mode: str = "off",
    auto_merge_paused: bool = False,
) -> dict[str, Any] | None:
    """Summarize staging, PR, merge gate, post-merge prod checks, and auto-revert state for a run."""
    pr_map = dict(pr_urls or {})
    r_st = (run_status or "").strip().lower()
    s_st = (simple_status or "").strip().lower()
    has_delivery_context = (
        bool(events)
        or bool(pr_map)
        or r_st in ("published", "ready_to_merge", "merged")
        or s_st == "ready_to_merge"
    )
    if not has_delivery_context:
        return None

    stage_status = "none"
    stage_summary = ""
    stage_at = ""

    gate_reason = ""
    gate_eligible: bool | None = None
    merge_at = ""
    merged_actor = ""
    is_merged = r_st == "merged"

    post_checks_by_win: dict[int, dict[str, Any]] = {}
    post_checks_unkeyed: list[dict[str, Any]] = []
    revert_pr_urls: dict[str, str] = {}
    ui_status = "none"
    ui_phase = ""
    ui_summary = ""
    ui_screenshots: list[str] = []
    ui_at = ""

    for ev in events:
        st = str(ev.get("stage") or "")
        state = str(ev.get("state") or "")
        at = str(ev.get("occurred_at") or "")
        raw_det = ev.get("details")
        det: dict[str, Any] = raw_det if isinstance(raw_det, dict) else {}

        if st == "stage_verify":
            if state == "deferred":
                stage_status = "deferred"
            else:
                ok_val = bool(det.get("ok")) if "ok" in det else (state == "confirmed")
                stage_status = "passed" if ok_val else "failed"
            stage_summary = str(det.get("summary") or "")[:240]
            stage_at = at
        elif st == "auto_merge":
            if state == "rejected":
                gate_eligible = False
                blockers = det.get("blockers")
                if isinstance(blockers, list) and blockers:
                    gate_reason = "; ".join(str(b) for b in blockers[:3])[:240]
                elif det.get("reason"):
                    gate_reason = str(det.get("reason"))[:240]
            elif "eligible" in det:
                gate_eligible = bool(det.get("eligible"))
                if not gate_eligible:
                    gate_reason = str(det.get("reason") or "")[:240]
                else:
                    gate_reason = ""
        elif st == "pr_merged" and state == "confirmed":
            is_merged = True
            merge_at = at
            merged_actor = str(det.get("actor") or "")
        elif st == "post_merge_check":
            is_deferred = state == "deferred"
            ok_val = False if is_deferred else (bool(det.get("ok")) if "ok" in det else (state == "confirmed"))
            win_raw = det.get("window_min")
            win = int(win_raw) if isinstance(win_raw, int) else (int(win_raw) if isinstance(win_raw, str) and win_raw.isdigit() else 0)
            entry = {
                "window_min": win,
                "ok": ok_val,
                "deferred": is_deferred,
                "summary": str(det.get("summary") or "")[:240],
                "at": at,
            }
            if win > 0:
                post_checks_by_win[win] = entry
            else:
                post_checks_unkeyed.append(entry)
            nested_rev = det.get("revert")
            if isinstance(nested_rev, dict):
                raw_nested_urls = nested_rev.get("pr_urls")
                if isinstance(raw_nested_urls, dict):
                    for alias, url in raw_nested_urls.items():
                        if url:
                            revert_pr_urls[str(alias)] = str(url)
        elif st in ("ui_stage_verify", "ui_post_merge"):
            ui_phase = "staging" if st == "ui_stage_verify" else "prod"
            ui_at = at
            ui_summary = str(det.get("summary") or "")[:240]
            raw_shots = det.get("screenshots")
            ui_screenshots = (
                [str(s).strip() for s in raw_shots if str(s).strip()][:5]
                if isinstance(raw_shots, list)
                else []
            )
            if state == "deferred":
                ui_status = "auth_expired" if bool(det.get("auth_expired")) else "deferred"
            elif state == "info" or (bool(det.get("skipped")) and bool(det.get("ok", True))):
                ui_status = "skipped"
            else:
                ok_ui = bool(det.get("ok")) if "ok" in det else (state == "confirmed")
                ui_status = "passed" if ok_ui else "failed"
            nested_rev_ui = det.get("revert")
            if isinstance(nested_rev_ui, dict):
                raw_nested_ui_urls = nested_rev_ui.get("pr_urls")
                if isinstance(raw_nested_ui_urls, dict):
                    for alias, url in raw_nested_ui_urls.items():
                        if url:
                            revert_pr_urls[str(alias)] = str(url)
        elif st == "auto_revert":
            raw_rev = det.get("revert_pr_urls")
            if isinstance(raw_rev, dict):
                for alias, url in raw_rev.items():
                    if url:
                        revert_pr_urls[str(alias)] = str(url)
            nested_rev2 = det.get("revert")
            if isinstance(nested_rev2, dict):
                raw_nested_urls2 = nested_rev2.get("pr_urls")
                if isinstance(raw_nested_urls2, dict):
                    for alias, url in raw_nested_urls2.items():
                        if url:
                            revert_pr_urls[str(alias)] = str(url)

    checks = [post_checks_by_win[w] for w in sorted(post_checks_by_win)] + post_checks_unkeyed
    passed_cnt = sum(1 for c in checks if c["ok"])
    failed_cnt = sum(1 for c in checks if not c["ok"] and not c.get("deferred"))
    deferred_cnt = sum(1 for c in checks if c.get("deferred"))
    expected_cnt = len(expected_post_merge_windows) if post_merge_enabled else 0

    is_failed_unpub = (
        (not is_merged)
        and (not pr_map)
        and (r_st in ("failed", "rejected", "error", "budget_exhausted") or s_st in ("needs_attention", "failed"))
    )

    if is_merged:
        merge_status = (
            "auto_merged" if merged_actor in ("autofixer:auto_merge", "supervisor:auto_merge") else "merged"
        )
    elif is_failed_unpub:
        merge_status = "none"
    elif auto_merge_paused and auto_merge_mode != "off":
        merge_status = "paused"
    elif gate_eligible is False:
        g_low = gate_reason.lower()
        if any(tok in g_low for tok in ("require_human", "high-risk", "migration", "deploy", "manual", "policy")):
            merge_status = "manual"
        elif classify_error(text=gate_reason) == "transient_infra":
            merge_status = "retrying"
        else:
            merge_status = "blocked"
    elif auto_merge_mode == "off":
        merge_status = "manual"
    else:
        merge_status = "ready"

    if not is_merged and not checks:
        pm_status = "none"
    elif failed_cnt > 0:
        pm_status = "failed"
    elif deferred_cnt > 0:
        pm_status = "deferred"
    elif expected_cnt > 0:
        if passed_cnt >= expected_cnt:
            pm_status = "passed"
        elif passed_cnt > 0:
            pm_status = "partial"
        else:
            pm_status = "pending"
    elif passed_cnt > 0:
        pm_status = "passed"
    else:
        pm_status = "none"

    pr_status = "merged" if is_merged else ("open" if pr_map else "missing")

    if ui_status == "none" and ui_verify_pending and is_merged:
        ui_status = "pending"
        ui_phase = "prod"

    # Determine concise Russian badge + semantic tone for feed card
    badge = ""
    badge_tone = "queued"
    if revert_pr_urls or pm_status == "failed":
        badge = "Прод ✗ · откат" if revert_pr_urls else "Прод ✗"
        badge_tone = "problem"
    elif ui_status == "failed":
        badge = "UI ✗"
        badge_tone = "problem"
    elif ui_status == "auth_expired":
        badge = "UI 🔑"
        badge_tone = "attention"
    elif ui_status in ("deferred", "pending"):
        badge = "UI ⏳"
        badge_tone = "attention"
    elif is_merged:
        if pm_status == "passed":
            base_pm = f"Прод ✓ {passed_cnt}/{expected_cnt}" if expected_cnt > 0 else "Прод ✓"
            badge = f"{base_pm} · UI ✓" if ui_status == "passed" else base_pm
            badge_tone = "done"
        elif pm_status == "deferred":
            badge = "Прод ⏳ (сервис)"
            badge_tone = "attention"
        elif pm_status == "partial":
            badge = f"Прод ✓ {passed_cnt}/{expected_cnt}"
            badge_tone = "attention"
        elif pm_status == "pending":
            badge = f"Прод ⏳ 0/{expected_cnt}"
            badge_tone = "attention"
        elif ui_status == "passed":
            badge = "UI ✓"
            badge_tone = "done"
        else:
            badge = "Автосмерджено" if merge_status == "auto_merged" else "Смерджено"
            badge_tone = "done"
    else:
        if stage_status == "failed":
            badge = "Стенд ✗"
            badge_tone = "problem"
        elif stage_status == "deferred":
            badge = "Стенд ⏳"
            badge_tone = "attention"
        elif merge_status == "paused":
            badge = "Пауза авто-мерджа"
            badge_tone = "problem"
        elif merge_status == "retrying":
            badge = "Ждёт автомерджа"
            badge_tone = "attention"
        elif merge_status == "manual" and gate_reason:
            badge = "Ручной мердж"
            badge_tone = "attention"
        elif pr_status == "missing" and s_st == "ready_to_merge":
            badge = "Нет PR"
            badge_tone = "problem"
        elif is_failed_unpub:
            badge = ""
        elif stage_status == "passed":
            badge = "Стенд ✓ · UI ✓" if ui_status == "passed" else "Стенд ✓"
            badge_tone = "done"
        elif ui_status == "passed":
            badge = "UI ✓"
            badge_tone = "done"
        elif stage_verify_enabled and s_st == "ready_to_merge":
            badge = "Без стенда"
            badge_tone = "queued"

    _ = ui_verify_enabled

    return {
        "stage_verify": {
            "status": stage_status,
            "summary": stage_summary,
            "at": stage_at,
        },
        "pr": {
            "status": pr_status,
            "count": len(pr_map),
        },
        "merge": {
            "status": merge_status,
            "reason": gate_reason,
            "at": merge_at,
        },
        "post_merge": {
            "status": pm_status,
            "passed": passed_cnt,
            "failed": failed_cnt,
            "expected": expected_cnt,
            "windows": list(expected_post_merge_windows),
            "checks": checks,
        },
        "ui_verify": {
            "status": ui_status,
            "phase": ui_phase,
            "summary": ui_summary,
            "screenshots": ui_screenshots,
            "at": ui_at,
        },
        "revert_pr_urls": revert_pr_urls,
        "badge": badge,
        "badge_tone": badge_tone,
        "gate_reason": gate_reason,
    }


def format_run_summary(run: dict[str, Any]) -> str:
    """Render a run row into a clean, concise plain-language Russian summary."""
    status = str(run.get("status") or "")
    raw_summary = str(run.get("summary") or "").strip()
    branch = str(run.get("branch") or "").strip()

    if raw_summary.startswith(("Задача:", "Причина:", "Исправлено:", "Что исправлено:", "Проверено", "PR (", "[Автосмерджено]")):
        return _compact_structured_summary(raw_summary)

    label = _STATUS_LABELS.get(status, status or "статус неизвестен")
    cleaned = format_short_error(raw_summary, max_chars=280) if "Traceback" in raw_summary else _clean_brief(raw_summary, max_chars=320)
    if status == "already_done":
        return f"Уже реализовано в коде. {cleaned}" if cleaned else "Уже реализовано в коде."
    if status in ("published", "ready_to_merge"):
        parts = [f"{label}: {branch}" if branch else label]
        if cleaned and not cleaned.startswith("Published "):
            parts.append(cleaned)
        else:
            parts.append("Проверки и ревью пройдены.")
        return "\n".join(parts)

    return f"{label}. {cleaned}" if cleaned else label
