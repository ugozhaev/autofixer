# Autofixer · 2 января 2027

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги, UI-раннеры и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Внедрена автономная браузерная UI-проверка (`ui-verification-runner`) до мерджа на стенде и после мерджа в проде — строго по `ui_path_patterns`, с обработкой истёкшей браузерной сессии (`auth_expired`), мягким режимом прода по умолчанию, скриншотами в Control API и Telegram `sendPhoto`.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `ruff`: OK, `mypy`: 64 файла без ошибок, `unittest`: `174/174 OK`, `docker compose config`: `OK`, `test_repo_hygiene.py`: `0` утечек; `node --check` для `app.js` и `clients/herdr-mod/main.js`: OK.
- **Автономная браузерная UI-проверка (`core/models.py`, `core/profiles.py`, `workflows/hooks.py`, `workflows/engine.py`, `workflows/supervisor.py`, `observability/store.py`, `core/summary.py`, `control/service.py`, `control/http.py`, `messengers/telegram.py`, `cli.py`, Web UI + Herdr):**
  - В `[project.autonomy]` добавлены `ui_path_patterns`, `ui_stage_verify_cmd`, `ui_post_merge_cmd`, `ui_verify_timeout_s`, `ui_post_merge_delay_min`, `ui_post_merge_always`, `ui_post_merge_hard_gate` (по умолчанию `false` — мягкий режим прода).
  - Расширен контракт внешних хуков (`auth_expired`, `skipped`, `screenshots`) с безопасной валидацией скриншотов внутри `<state_dir>/ui-artifacts/<run_id>/` (без traversal/symlink, `.png/.jpg/.jpeg/.webp`, до 5 файлов по 5 МБ) и автоочисткой старых скриншотов (14 дн / 2 дн при нехватке диска).
  - Пре-мердж `ui_stage_verify_cmd` в `engine.py`: пропускается для не-UI патчей; при `ok=false` возвращает задачу в цикл исправления; при `auth_expired`/`infra_error` переводит в `deferred_infra` с сохранением checkpoint и алертом `outage_alert:ui_auth:<project>`.
  - Пост-мердж Step 3d (`ui_post_merge_cmd`) в `supervisor.py`: пропускается для не-UI и уже проверенных на живом стенде (`covered_by_staging`, если `ui_post_merge_always=false`); в мягком режиме шлёт скриншот в Telegram (`sendPhoto`) и 1 раз возвращает в очередь без остановки авто-мерджа и без revert PR; в жёстком режиме включает circuit breaker и `create_revert_pr_chain`; при `auth_expired`/`infra_error` откладывает с backoff до 24ч без ложных откатов.
  - В `delivery_status` добавлен `ui_verify` и бейджи `UI ✓` / `UI ✗` / `UI ⏳` / `UI 🔑` (без искажения `count_post_merge_checks`), 5-й шаг полоски выкладки в Web UI и Herdr, а также `GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` (`read` scope).
- **Сквозная устойчивость к простоям сервисов, VPN и ИИ (`service-outage-resilience`):**
  - Единый классификатор `classify_error`, ретраи Git/хостинга, backoff в `runtime_flags`, `deferred_infra` с сохранением правок и `task_context`, Step 2a/2b/3c супервайзера (досоздание PR, довершение авто-мерджей, ретрай `pending_revert`).
- **Автономная проверка на стенде, безопасный авто-мердж и пост-контроль прода:**
  - `auto_merge = "safe"`, `forbidden_topics`, `stage_verify_cmd`, `post_merge_check_cmd`, `auto_revert_on_post_merge_failure`, 4-шаговая полоска `Стенд → PR → Мердж → Прод` (+ `UI`) в Web UI и Herdr.
- **Единая внутренняя очередь `internal_tasks`, разметка типов и `already_done` / `obsolete`:**
  - 9 статусов внутри Autofixer, строгий приоритет `internal_tasks` над устаревшей колонкой доски, `held` («не брать») → `deferred`, `paused` → «На паузе», видимость карантина `ReceiptStore`, бейджи типов (`Баг`/`Фича`/`Задача`…) и короткие причины статусов.
- **Минимальный контракт внешних досок, проектный контекст и отказоустойчивость:**
  - Вход по `assignee = "me"` и `TODO`, поддержка `LocalTracker` и нескольких досок, `project.instructions`/`skills`, автовосстановление после вылета/перезагрузки и защита диска.

### Идеи / бэклог

- **Обратная связь во внешние каналы после прода:** после мерджа отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
