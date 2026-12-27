# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Все 3 эшелона `autofixer-platform` реализованы (`23/23` задач OpenSpec), все сервисы, телеметрия, мульти-доска (Vibe + GitHub Issues), self-repair клон, Web UI, Herdr-мод и MCP-сервер подключены и проверены вживую.**

### Что проверено

- **Docker suite (`bash check.sh all`):** `36/36 OK`, 5/5 `docker/*.compose.yaml` валидны, `test_repo_hygiene.py` подтверждает 0 внутренних URL/секретов в публичном репо.
- **Живой контур (`~/.config/autofixer/` + `systemd --user`):**
  - Параллельный опрос двух разнородных досок (Vibe + GitHub Issues) через `autofixer-control.service`, `autofixer-worker.timer` и `POST /api/v1/control/poll` (`200 OK`).
  - VPN/proxy `preflight` и контейнер `autofixer-author` (`codex-cli 0.180.0`, `claude 2.1.312` — `OK`).
  - Офлайн `DockerCandidateRunner` (`autofixer-candidate`, `network_mode: none`) на целевом проекте (`59/59` тестов офлайн — `OK`).
  - ClickHouse sink (`autofixer.operation_events` под отдельным пользователем `autofixer`) — спул сброшен, живые события пишутся (`9` строк).
  - Веб-пульт (`:8420`, локально и по Tailscale) + `herdr-app check ~/.config/herdr-app/mods/autofixer-panel` (`check passed`, 0 ошибок) + `autofixer mcp` (stdio JSON-RPC `OK`) + Telegram-бот (`autofixer-telegram.service`, `active (running)`, whitelist, команды `/status`, `/pause`, `/resume`, `/idea`, `/task`, `/chatid`).
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse (локальный контейнер не публикует порт наружу) и Sentry DSN.

### Следующий шаг

1. По команде архивировать OpenSpec change `autofixer-platform` (`openspec archive`).
2. При необходимости добавить Telegram-бота (передав токен и `user_id`) и подключить дополнительные проекты в `~/.config/autofixer/profiles/`.
