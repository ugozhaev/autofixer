# Autofixer · 29 декабря 2026

## Назначение

Универсальная открытая мульти-репо платформа автономной разработки и автопочинки (`https://github.com/ugozhaev/autofixer`). Ядро не содержит доменной логики, внутренних URL или секретов; все рабочие профили, ключи, VPN-конфиги и оракулы подключаются снаружи (`~/.config/autofixer/`).

## Текущий этап

**Завершена волна сквозного упрощения отбора задач, схемы профилей и всех рабочих конфигов: с доски берутся только назначенные пользователю задачи (`assignee = "me"`), выбор проекта и пропуск некодовых задач полностью переданы модели (`project: skip` + кэш по версии), удалены `edit_paths` / `max_file_bytes` / `max_changed_files` / `approval` / `shared_board`. Живой контур активен.**

### Что реализовано и проверено

- **Docker suite (`bash check.sh all`):** `117/117 OK`, `test_repo_hygiene.py`: `0` утечек в публичном репо.
- **Отбор задач строго по `assignee` + модель решает, что брать (`trackers/vibe.py`, `triage/classifier.py`, `cli.py`):**
  - `TrackerConfig.assignee` передаётся нативно в `VibeTracker` (`assigneeId = "me"` в `list_pending`, `list_active_sprint_tasks`, `create_task` + автоподбор `teamId` через `get_project`), а также в `GitHubIssuesTracker`, `ForgejoIssuesTracker` и `InMemoryTracker`.
  - Модель (`TaskClassifier.classify`) проверяет каждую задачу в `TO DO` и сама выбирает проект или отвечает `project: skip` для некодовых/непрофильных задач; пропуски кэшируются по `(board_id, task_key, version)` в `store`.
  - Все 4 живых профиля переведены на `assignee = "me"` без `team`/`labels`/`task_types`/`approval`/`read_paths` (кроме `answer-checker` монорепо)/`edit_paths`/`max_file_bytes`/`max_changed_files`; 3 профиля `THP` (`autofixer-self`, `th-parser`, `th-ok-parser`) объединены на общую доску `th-vibe-thp`.
- **Чистый текстовый протокол с LLM и снятие скриптовых ограничений (`llm/providers.py`, `workflows/stages.py`, `reviewer.py`, `vcs/`):**
  - Все провайдеры и этапы работают в plain-text режиме (`schema={}`) без JSON-схем, `context`-хешей и скриптовой проверки содержимого.
  - Из `RepoConfig`, `profiles.py`, `workspace.py`, `patch.py` и `publish.py` удалены `edit_paths`, `max_file_bytes`, `max_changed_files` и `validate_source_text`; оставлена только защита `.git`, `.env*`, `secrets/**` и `forbidden_paths`.
  - В `AgyProvider` разрешены команды внутри `/workspace`, включён `worker_fallback` и read-only Telegram MCP (`telegram-ro`).
- **Единый цикл, 5 статусов и компактный супервизор (`workflows/engine.py`, `supervisor.py`, `control/`, Web UI, Herdr-мод):**
  - Единый цикл `edit -> verify -> review -> publish -> auto_merge`, компактный супервизор (~310 строк), 5 канонических статусов везде, живое переключение моделей (`Control API`, `MCP`, Telegram `/model`, Web UI, Herdr-мод).

### Идеи / бэклог

- **Обратная связь во внешние каналы после прода:** после мерджа отвечать реплаем в исходный чат Telegram или закрывать внешний тикет.
