# Autofixer · 29 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Завершён перевод LLM-взаимодействий на чистый текст и снятие скриптовых ограничений: убраны JSON-схемы, `context`-хеши, скриптовый анализ содержимого файлов и искусственные лимиты `edit_paths` / `max_changed_files` / `max_file_bytes` / команд в `/workspace`. Живой контур активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `116/116 OK`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Чистый текстовый протокол с LLM без JSON-схем (`llm/providers.py`, `workflows/stages.py`, `reviewer.py`, `triage/`, `messengers/channels.py`):**
  - Все провайдеры поддерживают plain-text режим (`schema={}`) без `--json-schema`, `response_format` и `validate_json_schema`.
  - В `stages.py` и `reviewer.py` убраны `AGENTIC_EDIT_SCHEMA`, `REVIEW_SCHEMA`, `context`-хеши и synth-вызовы: правки снимаются напрямую с диска, вердикт ревьюера читается из первой строки (`APPROVE`/`REJECT`) + обычный текст.
  - В `triage/classifier.py`, `triage/formalizer.py` и `messengers/channels.py` убраны JSON-схемы, `context`-хеши, `contains_secrets` и `json.dumps` — используется простой plain-text формат.
- **Снятие искусственных ограничений (`vcs/patch.py`, `vcs/workspace.py`, `vcs/publish.py`, `llm/providers.py`):**
  - Убраны `validate_source_text`, `max_changed_files`, `max_file_bytes`, отклонение удалений файлов и `edit_paths`-allowlist; оставлена только защита `.git`, `.env*`, `secrets/**` и `forbidden_paths`.
  - В `AgyProvider` разрешены команды внутри `/workspace` (блокируются только системные/auth пути контейнера и сетевые утилиты эксфильтрации).
  - Автоматический `worker_fallback` с 3-й попытки и чтение тредов Telegram MCP (`telegram-ro`).
- **Минимальная архитектура и 5 статусов (`workflows/engine.py`, `supervisor.py`, `control/`, Web UI, Herdr-мод):**
  - Единый цикл `edit -> verify -> review -> publish -> auto_merge` (включая разрешение конфликтов PR на месте).
  - Компактный супервизор (~310 строк): outbox, сброс зависших `running`, отслеживание мерджей/конфликтов PR, автосинк `origin/main` в runtime и уведомления в Telegram.
  - 5 статусов везде (`в работе`, `в очереди`, `на мердж`, `ошибка`, `готово` + `не брать`), живое переключение моделей (`Control API`, `MCP`, Telegram `/model`, Web UI, Herdr-мод).

### Идеи / бэклог

- **Фильтрация по `assignee` на доске** (сейчас берутся все задачи из `TO DO` по фильтрам `project`/`team`/`labels`/`task_types`).
- **Обратная связь во внешние каналы после прода:** после мерджа отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
