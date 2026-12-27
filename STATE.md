# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи.

## Текущий этап

**Реализованы все 3 эшелона OpenSpec change `autofixer-platform` (23/23 задач), все изменения запушены в `https://github.com/ugozhaev/autofixer` (`main`), проверки в Docker (`bash check.sh all`) зелёные (`33/33 OK` + 5/5 compose-файлов + repo-hygiene).**

### Что реализовано

- **Эшелон 1 (ядро):** чистый пакет `autofixer/`, мульти-репо профили (`core/profiles.py`, JSON Schema), санитайз секретов/ПДн (`core/security.py`), квитанции/карантин (`core/receipts.py`), локальный/Keeper `lease`, бюджеты и kill-switch (`core/budgets.py`), SQLite WAL журнал и JSON-логи (`observability/`), координированный мульти-репо VCS + двухфазная публикация с восстановлением (`vcs/`), параллельный опрос досок Vibe/GitHub/Forgejo (`trackers/`), роутинг и эскалация моделей + раздельный сильный ревьюер + штатный VPN (`proxy` / `vpn_sidecar`, fail-closed `preflight`) (`llm/`), офлайн `candidate` runner (`runners/`), багфикс-движок (`workflows/`), Service API + HTTP `/api/v1` + OpenAPI 3.1 + SSE (`control/`), CLI (`cli.py`).
- **Эшелон 2 (интеллект и процессы):** автоклассификатор проектов/типов/сложности и формализатор (`triage/`), ограниченная read-only навигация по большим репо (`workflows/explorer.py`), пайплайны `feature` (с HITL-одобрением плана), `chore`, `research`, `self-repair` (`workflows/self_repair.py`), draft PR/MR + rework для GitHub/Forgejo/Bitbucket (`vcs/hosting/`), внешние плагины-оракулы и удалённый runner (`runners/`), мониторинг логов (`monitors/` — `file_tail`, `docker_logs`, `clickhouse_logs`, `sentry_issues`, дедупликация, анти-шторм, санитайз).
- **Эшелон 3 (интерфейсы и телеметрия):** встроенный Web UI (`control/web/`), Telegram-шлюз с whitelist и инбоксом идей (`messengers/`), MCP-сервер (`control/mcp.py`), опциональный клиент-мод `clients/herdr-mod/`, fail-safe синки (`observability/sinks/` — ClickHouse со спулом, OTLP для Langfuse v3/Phoenix/Grafana, Sentry).

### Что проверено vs не запускалось вживую

- **Проверено в Docker (`bash check.sh all`):** 33/33 unit/integration тестов на синтетических мульти-репо Git, SQLite WAL, HTTP/SSE, MCP, Telegram, мониторах, синках и `test_repo_hygiene.py`; валидация всех 5 `docker/*.compose.yaml`; CLI `validate-profile` в Docker.
- **Не запускалось вживую:** боевые вызовы реальных LLM-провайдеров через `autofixer-author` / `autofixer-vpn`, живой опрос боевой доски Vibe/GitHub/Forgejo, реальный Telegram Bot API и `herdr-app check` на хосте.

### Следующий шаг

1. Выполнить `openspec archive` для `autofixer-platform` (синхронизировать главные спецификации в `openspec/specs/`), если ревью плана/кода устраивает.
2. Подключить первый внешний профиль реального проекта (вне репо) и прогнать живой smoke-тест с реальным `autofixer-author` (через `proxy` или `vpn_sidecar`) и доской в read-only режиме.
