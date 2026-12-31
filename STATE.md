# Autofixer · 31 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Внедрена сквозная устойчивость к простоям сервисов, VPN и ИИ-провайдеров (`service-outage-resilience`) на всех этапах — от префлайта и LLM-вызовов до пре-мердж стенда, PR-хостинга, авто-мерджа, пост-проверок прода и авто-откатов — поверх внутренней очереди `internal_tasks` и безопасного авто-мерджа (`auto_merge = "safe"`).**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `ruff`: OK, `mypy`: 64 файла без ошибок, `unittest`: `163/163 OK`, `docker compose config`: `OK`, `test_repo_hygiene.py`: `0` утечек; `node --check` для `app.js` и `clients/herdr-mod/main.js`: OK.
- **Сквозная устойчивость к простоям сервисов, VPN и ИИ (`core/resilience.py`, `workflows/hooks.py`, `vcs/hosting/`, `workflows/engine.py`, `workflows/supervisor.py`, `cli.py`, `control/service.py`, `core/summary.py`, Web UI + Herdr):**
  - Единый классификатор `classify_error` (`transient_infra` / `auth_expired` / `permanent`), короткие ретраи `retry_transient` для Git push и Bitbucket/Forgejo/GitHub API (с идемпотентным поиском открытого PR в `open_draft_pr`) и экспоненциальный backoff в `runtime_flags` (`2м → 5м → 15м → 30м` без жёсткого лимита повторов).
  - Мягкая обработка `VpnPreflightError` в воркере без падения таймера; отложенный статус `deferred_infra` при сбоях Git/LLM/стенда (с сохранением правок и `task_context`, без сжигания попыток и без карантина) + глобальный `infra_backoff:llm` и дедуплицированный алерт при истечении авторизации ИИ.
  - В супервайзере добавлены авто-досоздание пропущенных PR (Step 2a), авто-довершение зависших на сетевом сбое безопасных авто-мерджей с проверкой всех политик (Step 2b), неразрушающее откладывание `post_merge_check_cmd` при `infra_error=true` (без ложной паузы авто-мерджа и ложных откатов, до 24ч) и ретрай `pending_revert:<run_id>` (Step 3c); очистка рабочих директорий защищает `deferred_infra`.
  - В Control API, Web UI и Herdr `deferred_infra` отображается в очереди с причиной «Ожидает сервис / VPN», а `delivery_status` показывает `Стенд ⏳`, `Ждёт автомерджа` / `Автомердж ⏳` и `Прод ⏳ (сервис)` без искажения счётчиков провалов прода.
- **Видимость этапов выкладки и приоритет внутренних статусов (`observability/store.py`, `core/summary.py`, `control/service.py`, `control/web/`, `clients/herdr-mod/main.js`):**
  - Добавлен батч-сборщик событий выкладки `get_delivery_events_for_runs` и `delivery_status` в `/api/v1/tasks` и `/api/v1/tasks/{project}/{key}`: бейдж в ленте (`Стенд ✓/✗`, `Ручной мердж`, `Прод ⏳ 0/2`, `Прод ✓ 1/2`, `Прод ✓ 2/2`, `Прод ✗ · откат`) и 4-шаговая полоска `Стенд → PR → Мердж → Прод` с итогами окон и ссылками на revert-PR в карточке задачи (Web UI + Herdr).
  - В `canonical_task_status` явный внутренний статус (`ready`, `done`, `deferred`, …) получил строгий приоритет над устаревшей колонкой внешней доски (`board_status`).
- **Автономная проверка на стенде, безопасный авто-мердж и пост-контроль прода (`vcs/merge.py`, `workflows/hooks.py`, `workflows/engine.py`, `workflows/supervisor.py`, `core/profiles.py`, `control/service.py`, `cli.py`):**
  - В `[project.autonomy]` добавлены `auto_merge = "safe"`, `forbidden_topics` (жёсткое исключение тем до редактирования), `stage_verify_cmd` (внешний пре-мердж хук стенда JSON→JSON), `post_merge_check_cmd` + `post_merge_check_delays_min`, `auto_revert_on_post_merge_failure` и `quiet_auto_merge_notifications`.
  - В режиме `auto_merge = "safe"` автоматически мерджатся проверенные PR вне чёрного списка (`require_human_merge_paths` + миграции БД, SQL и конфиги деплоя/CI). При провале пост-проверки прода супервайзер ставит авто-мердж проекта на паузу (`auto_merge_paused:<project>`), создаёт `revert`-PR (`create_revert_pr_chain`) и шлёт алерт; в Control API добавлены `post_merge_stats` и `POST /api/v1/projects/{id}/autonomy/resume-auto-merge`.
  - Классификация общих досок в `cli.py` защищена от таймаутов провайдера: единичный сбой не роняет цикл воркера.
- **Разметка типов, причины статусов и детекция `already_done` (`core/summary.py`, `workflows/stages.py`, `workflows/engine.py`, `control/service.py`, `control/web/`, `clients/herdr-mod/main.js`):**
  - В single-pass триаж добавлено действие `TICKET_ACTION: already_done`: если задача уже реализована в коде, воркер переводит её в `done` (`runs.status = "already_done"`) без правок и без ложного откладывания.
  - В API (`/api/v1/tasks`, `/api/v1/tasks/{project}/{key}`), Web UI и панель Herdr добавлены бейджи типа (`Баг`/`Фича`/`Задача`…) и короткие причины для статусов `Готово`, `Отложено` и `Требует внимания` (`Уже реализовано в коде`, `PR смерджен`, `Закрыто на доске`, `Отложено: фича`, `Ошибка выполнения` и т.д.).
- **Единая внутренняя очередь и 9 статусов внутри Autofixer (`observability/store.py`, `cli.py`, `control/service.py`, `workflows/engine.py`, `workflows/supervisor.py`):**
  - Таблица `internal_tasks` (ключ `(board_id, task_key)`) — единственный источник очереди для воркера, панели и Telegram; по умолчанию задачи сортируются «новые сначала» (`created_at` desc) поверх ручного приоритета и зависимостей.
  - Повторный опрос внешней доски не сбрасывает `deferred` / `needs_attention` / `ready_to_merge` и не перезапускает разобранные задачи до явного возврата оператором (`ready`); внешнее закрытие (`DONE`/`closed`) автоматически переводит задачу в `done`.
  - Поддержка проектов без внешней доски (`tracker.type = "local"` или без секции `[tracker]` → `LocalTracker` + `LOCAL-<n>` в `internal_tasks`) и нескольких досок на проект (`[[trackers]]`).
- **Минимальный контракт внешних досок (`trackers/vibe.py`, `trackers/github_issues.py`, `trackers/forgejo_issues.py`, `trackers/poller.py`):**
  - Вход по исполнителю (`assignee = "me"` нативно в Vibe и через `/user` с кэшированием в GitHub/Forgejo) и универсальной категории `TODO` (`columnCategory = ["TODO"]` в Vibe, `state=open` в GitHub/Forgejo); `create_team` отделён от фильтра опроса `team`.
  - На внешнюю доску бот не переписывает описания, не двигает промежуточные колонки и не пишет комментарии при откладывании/ошибках/вылетах — только публикует ссылку на PR и закрывает задачу (`DONE` / `closed`) после мерджа.
- **Проектный контекст и отказоустойчивость (`core/profiles.py`, `workflows/stages.py`, `core/lease.py`, `core/budgets.py`):**
  - Профили поддерживают `project.instructions` и `project.skills`; `StageController` подгружает их вместе с `AGENTS.md`/`CLAUDE.md` активного проекта в промпт воркера.
  - Автовосстановление после вылета/перезагрузки, защита от нехватки диска, финализация двухфазной публикации и постоянный `tasks/<project>__<KEY>/workspace/` сохранены и привязаны к `internal_tasks`.

### Идеи / бэклог

- **Обратная связь во внешние каналы после прода:** после мерджа отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
- **Критерии доверия для авто-мерджа:** сформулировать правила, при которых часть PR можно снова мерджить автоматически.
