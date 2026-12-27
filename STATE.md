# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Реализованы и проверены 5 OpenSpec-изменений (`autofixer-platform`, `messenger-channel-intake`, `ticket-audit-and-sizing`, `sprint-management`, `staged-agentic-execution-and-diagnostics`); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-supervisor.timer`, `autofixer-telegram`, Web UI, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `62/62 OK`, `mypy` (`74` файла): `0` ошибок, `herdr-app check`: `passed`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Пошаговое агентное выполнение и устойчивость ревью (`staged-agentic-execution-and-diagnostics`):** всегда включённая read-only Фаза 1 (`models.investigate_first = true`, 180 с) с мини-спекой (`cause`, `plan`, `target_files`, `subtasks`, ранний выход в `missing_mcp_capabilities` или `needs_info`), последовательный `apply` по подзадачам с накоплением правок в `seed_overlay` и сохранением при таймауте (`PartialAgenticEditError`), ревью против спеки и `try/except` вокруг `reviewer.review` с агрегацией ошибок по всем тирам.
- **Независимый диагност инцидентов (`autofixer/workflows/investigator.py`):** out-of-band read-only LLM-диагностика повторяющихся сбоев и `stale_runs` мимо `WorkflowEngine` по `state.db` + санитайзнутому хвосту `journalctl`, исправленный суточный лимит self-repair (считает только `status='ticketed'`).
- **Изолированные провайдеры (`autofixer-author`):** `agy` и `dsh` (`@deepseek-ai/dsh`, `NARB_DISABLE_NATIVE_CACHE=1` для `noexec` `/tmp`), `runtime_hint` по репо, `world-readable` экспорт для `uid 65534`.
- **Человекочитаемые отчёты и аппрувы:** `autofixer/core/summary.py` + `autonomy.report_language`, `human_summary` в Telegram (с inline-кнопками `Одобрить`/`Отклонить`), Web UI (`:8420`) и Herdr-панели, автовозврат карточки в `To Do` после аппрува.
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Следующий шаг

1. Наблюдать прохождение задач в пошаговом режиме через `autofixer-worker.timer` и диагностику через `autofixer-supervisor.timer`.
2. Все 5 завершённых OpenSpec-изменений синхронизированы в `openspec/specs/` и архивированы в `openspec/changes/archive/`.
