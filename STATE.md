# Autofixer · 28 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Завершена полная зачистка всех компонентов платформы: удалены мёртвые и переусложнённые подсистемы (мониторы логов, внешние синки ClickHouse/OTLP/Sentry, `plugin`/`remote` раннеры, `KeeperLease`, `ProposalStore`, `auditor`/`explorer`/`investigator`, `git_audit`, дедуп-паузы, MCP-цепочки блокировок и промежуточные аппрувы). Живой контур активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `116/116 OK`, `herdr-app check`: `passed`, `node --check`: `OK`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Один прямой агентный конвейер (`workflows/engine.py`, `stages.py`, `reviewer.py`):**
  - Единый цикл `edit -> verify -> review -> publish -> auto_merge` (общий и для обычного запуска, и для разрешения конфликтов PR на месте без дублирования кода).
  - Максимальная автономность: убраны `missing_mcp_capabilities`, слепая отбраковка `needs_info`/`manual` до чтения кода и жёсткий запрет на лишние ключи JSON в ответах ревьюера/агента; добавлен автоматический `worker_fallback` с 3-й попытки и чтение тредов Telegram MCP (`telegram-ro`).
  - Diff-first спасение правок при битом/пустом JSON, SQLite-чекпоинты патчей, устойчивый read-only shell-аудит `AgyProvider`, `validate_source_text` только на null-байты.
  - Авто-мердж по политике `autonomy.auto_merge = "all"` (`vcs/merge.py`) после зелёных `verify` + независимого `review` + `git merge-tree` с защитой `require_human_merge_paths` и `FROZEN_SAFETY_PATTERNS`.
- **Минимальная схема профиля (`core/models.py`, `core/profiles.py`, `llm/router.py`):**
  - `AutonomyPolicy` (3 поля: `auto_merge = "off" | "all"`, `require_human_merge_paths`, `report_language`), `ModelPolicy` (6 полей: `worker`, `reviewer`, `reviewer_fallback`, `fast`, `max_attempts`, `auth_paths`), `BacklogPolicy` (2 поля: `stale_after_days`, `skip_task_types`), `RunnerConfig` (только `docker` + `timeout_s`).
  - Глобальный `[defaults]` в `models.toml` + живое переключение моделей на лету без рестарта (`Control API`, `MCP`, Telegram `/model`, Web UI, Herdr-мод).
- **Компактный супервизор (`workflows/supervisor.py`, ~310 строк вместо 1 369):**
  - Ровно 5 задач: доставка отложенного outbox в трекер, сброс зависших `running` (по живому `LocalLease`), отслеживание ручных мерджей и конфликтов PR (`pr_conflict`), автосинк `origin/main` в runtime (`runtime_deploy.py`) и дедуплицированные уведомления в Telegram.
- **Единые 5 статусов и панели управления (`control/`, Web UI / Telegram Mini App, Herdr-мод):**
  - 5 статусов везде (`в работе`, `в очереди`, `на мердж`, `ошибка`, `готово` + `не брать`), включая фильтры, бейджи и Статистику по статусам; вкладки `Задачи`, `Проекты`, `Статистика`, приоритет/hold очереди, интейк через анализатор, встроенные диалоги с учётом расходов, долгоживущие Telegram Mini App сессии и `ServiceHealthMonitor`.
- **Трекеры и мессенджеры:** `Vibe` (батч-синк + outbox), `GitHub`, `Forgejo`; Telegram-бот, каналы (чистый LLM-фильтр без эвристических костылей), read-only Telegram MTProto MCP (`messengers/telegram_mcp.py`).

### Идеи / бэклог

- **Обратная связь во внешние каналы после прода:** после мерджа отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
- **Проверка на тестовом стенде перед мерджем** для критичных изменений.
