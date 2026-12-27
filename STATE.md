# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Реализованы и проверены 4 OpenSpec-изменения (`autofixer-platform` 23/23, `messenger-channel-intake` 7/7, `ticket-audit-and-sizing` 7/7, `sprint-management` 5/5); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-telegram`, Web UI, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `58/58 OK`, `mypy` (`72` файлов): `0` ошибок, 5/5 `docker/*.compose.yaml` валидны, `test_repo_hygiene.py` подтверждает 0 утечек в публичном репо.
- **Агентный режим, ревью и MCP (`autofixer-author`):** изолированный агентный `agy` поверх очищенной копии мульти-репо (`agentic_executor`, read-only `agentic_reviewer` с `:ro`-монтированием, `shlex`-белый список read-only команд поиска, доступ к собственным spilled-выходам инструментов при запрете секретных подкаталогов, хостовая валидация diff и `risk_paths`), внешние read-only `[[mcp_servers]]`, гейт `mcp_capability_needed`, каскады `triage_escalation` и `reviewer_fallback`.
- **Автономный супервизор (`autofixer supervisor`):** восстановление зависших `running`, авто-консолидация `mcp_capability_needed` в единый follow-up тикет (`autonomy.auto_mcp_readonly`), таблица `task_dependencies` с авторазблокировкой родительских тикетов при закрытии блокера, автопостановка повторяющихся сбоев движка в `autofixer-self` (с cooldown/storm-breaker) и дедуплицированные Level-2 алерты в Telegram.
- **Прослушка каналов и бэкфилл (`messenger-channel-intake`):** `[[telegram.channels]]` с правами строго `intake` для не-админов, фильтры `keywords`/`llm`/`hybrid`, `reply_to_message_id`, `/intake` по реплаю, `autofixer import-chat`, сквозное создание тикетов через `ControlService.intake_handler` и исправленный `VibeTracker.create_task`.
- **Аудит актуальности, квоты и approval-колонка (`ticket-audit-and-sizing`):** 0-токенный `git_audit` + `TicketAuditor`, пакетный `git cat-file --batch` с точечным исключением файлов с секретами, пост-эксплорейшн оценка сложности, `risk_paths`, `not_reproducible`, fresh-first очередь, `[backlog]` квоты, опциональный столбец `tracker.approval`.
- **Ведение спринтов (`sprint-management`):** `[sprint]` в профилях, автопривязка новых тикетов к `sprintId="active"` (с фоллбэком в бэклог), приоритет активного спринта при опросе, автодобор `refill_active_sprint`, детектор зависших карточек, `autofixer sprint status|refill` и `/sprint` в Telegram.
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Следующий шаг

1. При необходимости настроить верификацию и снять с паузы подключённые внешние проекты в `~/.config/autofixer/profiles/`.
2. По команде архивировать завершённые OpenSpec-изменения (`openspec archive`).
