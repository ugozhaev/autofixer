# Autofixer · 28 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Реализованы, проверены и заархивированы 7 OpenSpec-изменений (включая `plan-review-and-conflict-resolution` и `operator-confirmed-pr-merge`); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-supervisor.timer`, `autofixer-telegram`, Web UI, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `65/65 OK`, `mypy` (`74` файла): `0` ошибок, `herdr-app check`: `passed`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Пошаговое агентное выполнение + независимое ревью планов (`plan_review`):** read-only Фаза 1 на сильном планере (`models.planner`, таймаут `600s`) -> текстовое ревью плана независимым ревьюером (`approved` / 1 доработка `needs_revision` / пауза `plan_review_rejected` в `awaiting_approval` с авто-возобновлением) -> последовательный `apply` по подзадачам (`900s`/`1200s`) с переносом `seed_overlay` и офлайн-проверкой в `candidate` (`1024m` RAM, `network_mode: none`).
- **Удалённые базовые ветки, draft PR и контроль конфликтов (`git merge-tree`):** работа от `origin/master` / `origin/main` без трогания рабочей копии, авторизация Bitbucket/Forgejo через `~/.netrc`, кликабельные и копируемые ссылки PR в Vibe/Telegram/Web UI/Herdr, проверка конфликтов `git merge-tree --write-tree` до открытия PR и фоновый контроль открытых PR в супервизоре (авто-пометка `merged` с разблокировкой зависимых задач и автовозврат конфликтующих задач в `TO DO`).
- **Снижение ложных отказов без ослабления периметра:** многострочные read-only команды (`\\\n`) и `awk`/`sed` в `AgyProvider`, допуск синтетических тестовых строк в тестовых файлах при сохранении жёсткой блокировки реальных токенов/ключей, снятие `WIP:` в Forgejo для готовности PR к ручному мерджу.
- **Независимый диагност инцидентов (`autofixer/workflows/investigator.py`):** out-of-band LLM-диагностика повторяющихся сбоев и `stale_runs` (`45 мин`) по `state.db` + `journalctl`.
- **Двухшаговый ручной `Merge PRs` (`operator-confirmed-pr-merge`):** `POST /api/v1/runs/{run_id}/merge` (`control` scope, `confirm=false` preflight с `git merge-tree` + проверкой статусов PR -> `confirm=true` последовательный мердж по `merge_order`, статус `merged`, комментарий в трекер и немедленная разблокировка зависимых задач) с двухшаговым подтверждением в Herdr-панели, Web UI и Telegram.
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Следующий шаг

1. Наблюдать прохождение задач через `plan_review`, `draft_pr` и пост-PR контроль конфликтов/мерджей.
2. По запросу — спроектировать кнопку ручного `Merge` в интерфейсе (с проверкой статусов CI и порядка репо) и/или слой проверки на тестовом стенде.
