# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Все 3 эшелона `autofixer-platform` реализованы (`23/23` задач OpenSpec) и проверены вживую на первом внешнем проекте. Встроенная веб-панель (`autofixer-control.service`) и воркер (`autofixer-worker.timer`) работают на dev-сервере; все изменения запушены в `main`.**

### Что проверено

- **Docker suite (`bash check.sh all`):** `34/34 OK`, 5/5 `docker/*.compose.yaml` валидны, `test_repo_hygiene.py` подтверждает 0 внутренних URL/секретов в публичном репо.
- **Живой контур на внешнем профиле (через `~/.config/autofixer/`):**
  - Внешняя доска Vibe (MCP-over-HTTP + SSE) — живой опрос через `autofixer run --once`, `autofixer-worker.timer` и `POST /api/v1/control/poll` (`200 OK`).
  - VPN/proxy `preflight` и контейнер `autofixer-author` — живые пробы `codex-cli 0.180.0` и `claude 2.1.312` (`OK`).
  - Офлайн `DockerCandidateRunner` (`autofixer-candidate`, `network_mode: none`) — живой экспорт approved-файлов и прогон 59 тестов целевого проекта офлайн (`OK`).
  - Веб-пульт `autofixer-control.service` на `:8420` — проверены `GET /`, `/openapi.json`, `/api/v1/status`, `/api/v1/control/poll`, `/api/v1/events/recent` и доступность по Tailscale.
- **Не проверялось вживую:** реальное исправление боевой задачи end-to-end (очередь сейчас `pending: 0`), реальный Telegram Bot API и `herdr-app check` на хосте.

### Следующий шаг

1. При появлении первой задачи в `TO DO` наблюдать первый боевой end-to-end цикл починки и ревью (или создать тестовую карточку для сквозной проверки).
2. По команде архивировать OpenSpec change `autofixer-platform` (`openspec archive`) и подключить следующие внешние проекты в `~/.config/autofixer/profiles/`.
