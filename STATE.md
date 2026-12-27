# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Все 4 OpenSpec-изменения реализованы (`autofixer-platform`, `messenger-channel-intake`, `ticket-audit-and-sizing`, `sprint-management`); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-supervisor.timer`, `autofixer-telegram`, Web UI, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `59/59 OK`, `mypy` (`73` файла): `0` ошибок, `herdr-app check`: `passed`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Изолированные провайдеры (`autofixer-author`):** `agy` (агентный исполнитель + read-only ревьюер + MCP allowlist + `shlex`-фильтр read-only команд) и `dsh` (`@deepseek-ai/dsh`, `NARB_DISABLE_NATIVE_CACHE=1` для `noexec` `/tmp`, без bash/web/telemetry).
- **Сохранение прогресса и офлайн-проверка:** `runtime_hint` по каждому репо, `world-readable` экспорт для `uid 65534` при `UMask=0077`, восстановление валидных правок с диска при пустом финальном JSON, перенос прогресса между попытками (`seed_overlay` после `verify`/`review` и `PartialAgenticEditError` при таймауте), 2-фазный `run_agentic_investigate` для `complexity=high`.
- **Человекочитаемые отчёты и аппрувы:** `autofixer/core/summary.py` + `autonomy.report_language`, показ `human_summary` в Telegram (с inline-кнопками `Одобрить`/`Отклонить`), Web UI (`:8420`) и Herdr-панели, автовозврат карточки в `To Do` после аппрува `feature_plan`/`risk_path`/`audit_confirm`.
- **Автономный супервизор (`autofixer supervisor`):** восстановление зависших `running`, авто-консолидация `mcp_capability_needed` в единый тикет (`auto_mcp_readonly`), `task_dependencies` с авторазблокировкой, автопостановка повторяющихся сбоев в `autofixer-self` и дедуплицированные алерты в Telegram.
- **Прослушка каналов и ведение спринтов:** `[[telegram.channels]]` с правами строго `intake` для не-админов, бэкфилл `autofixer import-chat`, `[sprint]` с автопривязкой и автодобором, `git_audit` с фильтрацией старых веток/коммитов.
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Следующий шаг

1. Наблюдать публикацию веток в подключённых внешних проектах через `autofixer-worker.timer` и `autofixer-supervisor.timer`.
2. По команде архивировать завершённые OpenSpec-изменения (`openspec archive`).
