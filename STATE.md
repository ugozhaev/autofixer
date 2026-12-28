# Autofixer · 28 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Реализованы, проверены и заархивированы 15 OpenSpec-изменений (включая `done-lifecycle-and-sprint-feed-cleanup`, `telegram-mini-app-and-web-dialogs` и `panel-ticket-intake-routing`); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-supervisor.timer`, `autofixer-telegram`, Web UI / Telegram Mini App, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `102/102 OK`, `herdr-app check`: `passed`, `node --check`: `OK`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Пошаговое агентное выполнение + независимое ревью планов (`plan_review`):** read-only Фаза 1 на сильном планере (`models.planner`, таймаут `600s`) -> текстовое ревью плана независимым ревьюером (`approved` / 1 доработка `needs_revision` / пауза `plan_review_rejected` в `awaiting_approval` с авто-возобновлением) -> последовательный `apply` по подзадачам (`900s`/`1200s`) с переносом `seed_overlay` и офлайн-проверкой в `candidate` (`1024m` RAM, `network_mode: none`).
- **Удалённые базовые ветки, draft PR и контроль конфликтов (`git merge-tree`):** работа от `origin/master` / `origin/main` без трогания рабочей копии, авторизация Bitbucket/Forgejo через `~/.netrc`, кликабельные и копируемые ссылки PR в Vibe/Telegram/Web UI/Herdr, проверка конфликтов `git merge-tree --write-tree` до открытия PR и фоновый контроль открытых PR в супервизоре (авто-пометка `merged` с разблокировкой зависимых задач и автовозврат конфликтующих задач в `TO DO`).
- **Снижение ложных отказов без ослабления периметра:** многострочные read-only команды (`\\\n`) и `awk`/`sed` в `AgyProvider`, допуск синтетических тестовых строк в тестовых файлах при сохранении жёсткой блокировки реальных токенов/ключей, снятие `WIP:` в Forgejo для готовности PR к ручному мерджу.
- **Независимый диагност инцидентов (`autofixer/workflows/investigator.py`):** out-of-band LLM-диагностика повторяющихся сбоев и `stale_runs` (`45 мин`) по `state.db` + `journalctl`.
- **Двухшаговый ручной `Merge PRs` (`operator-confirmed-pr-merge`):** `POST /api/v1/runs/{run_id}/merge` (`control` scope, `confirm=false` preflight с `git merge-tree` + проверкой статусов PR -> `confirm=true` последовательный мердж по `merge_order`, статус `merged`, комментарий в трекер и немедленная разблокировка зависимых задач) с двухшаговым подтверждением в Herdr-панели, Web UI и Telegram.
- **Двухвкладочный интерфейс ленты задач и проектов (`task-feed-and-project-tabs-ui`) + лимиты, диалоги, синхронизация статусов и расходы (`project-limits-and-task-dialog`):**
  - SQLite: `runs.task_title`/`ticket_url`/`board_status`/`board_synced_at`, атрибуция `budget_usage` по моделям/провайдерам/input-output токенам, таблица `dialog_messages` (с отказом на секреты и редакцией PII), runtime-оверрайды лимитов проектов в `BudgetManager`.
  - Control API: `GET /api/v1/tasks[/{pid}/{key}]` (разделение `effective_status` и `last_run_status`, корзина `queued`, автосинхронизация с доской + `POST .../sync`), `POST /api/v1/projects/{id}/limits`, `GET/POST .../messages` (режимы `chat`/`note`/`note_and_requeue`/`intake`), `GET /api/v1/costs` (по моделям, задачам, проектам, дням) и `GET/POST /api/v1/sprints[/refill]`.
  - Herdr-мод и Web UI: 3 вкладки (`Задачи` | `Проекты` | `Расходы`), модальные окна лимитов и встроенный живой терминал агента в окне диалога (`kind: "window"`, переключатель агентов и многострочные заметки наверху, подсказки на кнопках).
- **Учёт расходов интерактивных диалогов и мост к трекеру (`interactive-dialog-metering-and-tracker-tools`):**
  - SQLite `dialog_sessions` + инкрементальные парсеры локальных логов (`autofixer/control/dialog_usage.py` для `agy`, `claude`, `codex`, `opencode`) с записью дельт в `budget_usage`, `GET /api/v1/costs` и итоги задач + фоновая синхронизация каждые 15с и отображение расхода сессии в шапке окна Herdr.
  - Мост к трекеру (`VibeTracker.update_task` с `expectedVersion`, HTTP `/api/v1/projects/{id}/tracker/tasks` и `/api/v1/tasks/{id}/{key}/tracker*`, 5 MCP-инструментов и CLI `python3 -m autofixer.cli dialog-tracker <show|list|comment|update|create>`) с отказом на секреты, редакцией PII и мгновенным обновлением `board_status` / `dialog_messages`.
- **Мониторинг доступности сервисов (`service-health-and-project-dependencies`):**
  - `autofixer/control/health.py` (`ServiceHealthMonitor`): автообнаружение трекеров (`Vibe`, `GitHub`, `Forgejo`), PR-хостинга (`Bitbucket`, `Forgejo`, `GitHub`), проектных MCP-серверов, `Docker`/`Remote` раннеров, `Proxy/VPN` и `ClickHouse`, кеш с фоновым обновлением раз в 60с и ручная перепроверка `POST /api/v1/services/check`.
  - В шапке Herdr и Web UI отображаются индикаторы доступности общих сервисов (включая `Vibe` и деградировавшие сервисы), а во вкладке «Проекты» — статусы связанных сервисов на карточке и в деталях проекта.
- **Приоритет в очереди и запрет взятия в работу (`task-queue-priority-and-hold`):**
  - SQLite `task_queue_controls` (по `(board_id, task_key)`: `priority -1000..1000`, `held`, `reason`) и `board_queue_items` (снимок pending-задач доски); `order_tasks_with_queue_controls` в `autofixer/core/budgets.py` + `autofixer/cli.py` отфильтровывает `held`-задачи до классификации/клейма (0 токенов) и сортирует очередь по убыванию приоритета.
  - `POST /api/v1/tasks/{project_id}/{task_key}/queue` (`top`/`up`/`down`/`bottom`/`reset`/`hold`/`unhold`), MCP-инструмент `autofixer_set_task_queue`, отображение незапущенных `TO DO` задач с `#1`, `#2`, ... и статусом `не брать` + кнопки управления очередью в Herdr и Web UI.
- **Двусторонний outbox трекера, батч-синк Vibe и цикл закрытия задач (`done-lifecycle-and-sprint-feed-cleanup`):**
  - `VibeTracker.get_tasks_batch` (до 50 задач за 1 вызов, без `list_task_comments`), общий 5-минутный троттлинг `sync:board_state:last_ts`, отказ от мгновенного ретрая на `401/403/429` и SQLite-очередь `pending_tracker_ops` (`autofixer/trackers/outbox.py`) для переживания разрывов.
  - Поле `tracker.done` (`DONE` / `closed`), распознавание и закрытие `state=closed` в GitHub/Forgejo, перевод `already_done`/`obsolete`/мерджей в `DONE`, защита супервизора от позднего `pr_merged` поверх терминальных статусов, хранение `runs.sprint_id` + `board_sprints` и авто-скрытие `done`-задач закрытых спринтов из `GET /api/v1/tasks` (`include_archived=true`).
- **Telegram Mini App и исправление веб-диалогов (`telegram-mini-app-and-web-dialogs`):**
  - `POST /api/v1/auth/telegram` (`HMAC-SHA256` проверка Telegram `initData`, свежесть `auth_date`, строгий allowlist `AUTOFIXER_TELEGRAM_ALLOWED_USERS`, временные in-memory Bearer-сессии), `AUTOFIXER_TELEGRAM_WEBAPP_URL` (`https://`), кнопка меню «Панель» (`setChatMenuButton`) и `/app` в боте, мобильная адаптация Web UI с `telegram-web-app.js` / `BackButton` / deep-links, поддержка незапущенных задач из `board_queue_items` в диалогах и закреплённый текстовый поиск в панели Herdr.
- **Создание тикетов/идей через анализатор во всех интерфейсах (`panel-ticket-intake-routing`):**
  - `TaskClassifier.classify_intake` определяет `intent` (`ticket` / `idea` / `ambiguous`) и `project_id` с опорой на санитайзнутые метаданные проектов/README; `POST /api/v1/intake` поддерживает `auto_intent`, `dry_run` и немедленный `upsert_board_queue_item`; при сомнениях создаётся `intake_routing` approval с выбором проекта или сохранением в инбокс (`POST /api/v1/approvals/{id}/approve` с `project_id`).
  - Кнопка `+ Тикет` с режимом «Авто (тикет или идея)», предпросмотром, инлайн-уточнением и отчётом о действии в Web UI / Telegram Mini App (`BackButton`) и Herdr-моде; в Telegram-боте личные сообщения, `/task` и `/intake` идут через анализатор с inline-кнопками (`rt:<id>:<idx>` ≤ 64 байта).
  - В `docker/candidate.compose.yaml` и `autofixer/runners/base.py` добавлен `PYTHONDONTWRITEBYTECODE=1` для исключения ложных падений `verify` из-за кеша `.pyc`.
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Идеи / бэклог

- **Единая двусторонняя модель «внешние источники обращений ↔ рабочая доска → обратная связь после прода»:**
  - Входящие каналы (Telegram-чаты поддержки, публичные GitHub Issues, в будущем — прямые helpdesk-коннекторы без Telegram-прослойки) создают/связывают задачи на единой рабочей доске с жёсткой редакцией PII/секретов.
  - После починки и подтверждения выкладки на прод система автоматически закрывает обратную петлю: отвечает реплаем в исходное сообщение Telegram (`reply_to_message_id`), комментирует и закрывает исходный GitHub Issue или обновляет/закрывает тикет в helpdesk.
- **Слой проверки на тестовом стенде перед ручным мерджем** (прогон контрольного сценария и регресса в связанных модулях).
