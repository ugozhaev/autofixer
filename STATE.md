# Autofixer · 27 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Реализованы и проверены все 3 OpenSpec-изменения (`autofixer-platform` 23/23, `messenger-channel-intake` 7/7, `ticket-audit-and-sizing` 7/7); живой контур (`autofixer-control`, `autofixer-worker.timer`, `autofixer-telegram`, Web UI, Herdr-мод, ClickHouse, MCP) активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `47/47 OK`, `mypy` (`70` файлов): `0` ошибок, 5/5 `docker/*.compose.yaml` валидны, `test_repo_hygiene.py` подтверждает 0 утечек в публичном репо.
- **Прослушка каналов и бэкфилл (`messenger-channel-intake`):**
  - Внешние правила `[[telegram.channels]]` с правами строго `intake` для не-админов, фильтрами `keywords`/`llm`/`hybrid`, `reply_to_message_id` и `/intake` по реплаю.
  - CLI `autofixer import-chat` для бэкфилла истории Telegram Desktop (`result.json`, `--dry-run`, `--apply`, `--since`, опциональный `--reply`, дедупликация по `chat_id:message_id`).
  - Сквозное создание тикетов через `ControlService.intake_handler` и исправленный контракт `VibeTracker.create_task` (`teamId`, `labelIds`, `idempotencyKey`, `contentFormat="markdown"`).
- **Аудит актуальности и квоты бэклога (`ticket-audit-and-sizing`):**
  - 0-токенный `git_audit` (`git log --since`, коммиты/ветки по ключу) + дешёвый LLM-аудит (`TicketAuditor`: `still_valid`/`already_done`/`partially_done`/`obsolete`/`needs_info`/`needs_approval`), гидратация `created_at` и комментариев в трекерах, read-only CLI `autofixer audit`.
  - Пост-эксплорейшн оценка сложности (`compute_effective_complexity`), аппрув на `risk_paths`, пропуск `Epic`, остановка `repro-first` (`not_reproducible`), fresh-first очередь и дневные квоты на старый бэклог (`[backlog]`, миграция `runs.is_backlog`).
- **Не подключено (нет внешних endpoint/DSN на хосте):** OTLP Langfuse и Sentry DSN.

### Следующий шаг

1. При необходимости подключить внешний профиль проекта и правило `[[telegram.channels]]` под нужный групповой чат в `~/.config/autofixer/`.
2. По команде архивировать завершённые OpenSpec-изменения (`openspec archive`).
