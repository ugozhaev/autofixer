# Autofixer · 28 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Выполнено радикальное упрощение ядра и профилей (-4 300+ строк легаси-кода и флагов): остался один прямой агентный конвейер `work -> verify -> fix -> review -> publish -> auto_merge`. Живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-supervisor.timer`, `autofixer-telegram`, Web UI / Telegram Mini App, Herdr-мод, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `131/131 OK`, `herdr-app check`: `passed`, `node --check`: `OK`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Единый автономный конвейер без легаси-веток:**
  - Полностью удалены `workflows/auditor.py`, `workflows/explorer.py`, `vcs/git_audit.py`, неагентный режим (`generate_plan`/`generate_candidate`), Фаза 1 (`investigate_first`), `plan_review`, нарезка `subtasks`, все промежуточные паузы (`triage_confirm`, `audit_confirm`, `risk_path`, `feature_plan`, `plan_review_rejected`, дедуп-паузы), санитайзинг тикетов в воркфлоу и эвристический фильтр коротких сообщений в чатах.
  - Минимальная схема профиля: `AutonomyPolicy` (4 поля: `auto_merge = "off" | "all"`, `require_human_merge_paths`, `report_language`, `auto_mcp_readonly`), `ModelPolicy` (6 полей: `worker`, `reviewer`, `reviewer_fallback`, `fast`, `max_attempts`, `auth_paths`), `BacklogPolicy` (2 поля: `stale_after_days`, `skip_task_types`).
  - Глобальный `[defaults]` в `models.toml` + мгновенное переключение моделей на лету без рестарта (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`, MCP, Telegram `/model`, Web UI и Herdr-мод).
  - Устойчивый цикл исполнения: diff-first спасение правок при битом/пустом JSON, SQLite-чекпоинты патчей между попытками и рестартами, устойчивый read-only shell-аудит `AgyProvider`, проверка `validate_source_text` только на null-байты.
  - Авто-мердж по политике `autonomy.auto_merge = "all"` (`autofixer/vcs/merge.py`) после зелёных `verify` + независимого `review` + `git merge-tree` с защитой `require_human_merge_paths` и `FROZEN_SAFETY_PATTERNS`, переводом задачи в `DONE` и разблокировкой зависимых задач.
- **Конфликты PR на месте (`pr_conflict`):** `build_conflict_resolution_seed` + `publish_merge_resolution` (2-родительский merge-коммит + fast-forward push без дублей PR), авто-возврат конфликтующих PR в `TO DO` с приоритетом и авто-мердж после разрешения.
- **Самопочинка и автовыкладка (`runtime_deploy.py`):** изолированная копия против замороженных проверок безопасности, опциональный `[runtime.deploy]` с smoke-check, автооткатом, синхронизацией ветки и клиентских файлов (`sync_files`).
- **Супервизор и независимый диагност (`supervisor.py`, `investigator.py`):** авто-восстановление зависших запусков (`45 мин`), авто-снятие старых промежуточных аппрувов, авто-реанимация упавших блокеров (`<= 2` попытки) и разблокировка задач после отклонённых/мёртвых блокеров, out-of-band LLM-диагностика, хранение `board_poll` в `runtime_flags`.
- **Канонические 5 статусов и панели управления (Control API, MCP, Web UI / Telegram Mini App, Herdr-мод):**
  - 5 статусов (`в очереди`, `в работе`, `на мердж`, `готово`, `ошибка`), вкладки `Задачи`, `Проекты`, `Статистика` (расходы и время по проектам/задачам/моделям/дням/статусам), приоритет и `hold` очереди, интейк через анализатор, встроенные диалоги с учётом расходов (`dialog_usage.py`), долгоживущие Telegram Mini App сессии и мониторинг сервисов (`ServiceHealthMonitor`).
- **Двусторонний outbox трекера и read-only Telegram MCP:** `VibeTracker.get_tasks_batch`, `pending_tracker_ops`, `autofixer/messengers/telegram_mcp.py` (Bearer + allowlist чатов + 5 read-only инструментов).
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN (ClickHouse отключён в `execution.toml`).

### Идеи / бэклог

- **Обратная связь во внешние каналы после прода:** после мерджа и выкладки отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
- **Проверка на тестовом стенде перед мерджем** для критичных изменений.
