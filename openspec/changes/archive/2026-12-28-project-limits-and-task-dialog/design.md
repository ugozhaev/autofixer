# Design

## Context

See `proposal.md` for motivation and scope. Existing architecture facts verified in the codebase and live SQLite database:
- `BudgetManager` (`autofixer/core/budgets.py`) already reads live operator kill-switch state from SQLite `runtime_flags` (`pause:project:<id>`), shared by both `autofixer-control` and `autofixer-worker`.
- `budget_usage` (`autofixer/observability/store.py`) already holds 1,119+ rows with `(id, day, project_id, run_id, tokens, cost_usd, recorded_at)` and `ModelRouter.invoke` (`autofixer/llm/router.py`) is the single recording choke point with direct access to `tier.model`, `tier.provider`, `tier.name`, `result.input_tokens`, and `result.output_tokens`.
- `autofixer control` (`autofixer/cli.py`) already accepts `--models` and builds `optional_router = _build_optional_router(...)`, and `TrackerAdapter` (`autofixer/trackers/base.py`) already implements `get_task`, `post_comment`, and `transition`.
- `DONE_STATUSES` in `autofixer/workflows/supervisor.py` already defines canonical terminal tracker statuses (`done`, `closed`, `resolved`, `completed`, `merged`, `готово`, `выполнено`, `закрыто`).
- Herdr (`gpui-base` + `herdr`) natively supports `InputState` / `Input` (created in `init()`, never `render()`) and `openOverlay({ mod: "autofixer-panel", kind: "modal", ... })` for focused modal dialogs.

## Goals / Non-Goals

**Goals:**
- Allow immediate, audited runtime tuning of per-project numeric budget and concurrency limits from Web UI and Herdr without touching TOML profile files or restarting workers.
- Provide focused, sanitized dialog threads for both individual tasks (`chat`, `note`, `note_and_requeue`) and projects (`chat`, `note`, `intake`).
- Keep task statuses in sync with external tracker edits/closures on every poll cycle and on-demand per task.
- Record per-call model/provider/tier/token attribution in `budget_usage` and expose a dedicated `GET /api/v1/costs` analytics endpoint powering a **Расходы** tab in both panels.
- Preserve zero external frontend build steps and all security boundaries (`read` vs `control` scopes, `Idempotency-Key`, secret rejection, PII redaction, no host execution).

**Non-Goals:**
- Mutating external TOML profile files on disk or exposing security policies (`edit_paths`, `verify_commands`, `forbidden_paths`, `mode`) over HTTP.
- Running agentic shell/tool loops inside dialog `chat` (strictly single-turn read-only LLM completion over sanitized context).
- Retroactively fabricating model names for legacy `budget_usage` rows recorded before model attribution existed.

## Decisions

### 1. Runtime Per-Project Limit Overrides (`autofixer/core/budgets.py`)
- **Storage:** SQLite `runtime_flags` key `limits:project:<project_id>` storing canonical JSON containing only the allowed numeric keys:
  - `daily_cost_usd` (`float`, `0.01 <= v <= 10000.0`)
  - `daily_tokens` (`int`, `1000 <= v <= 1_000_000_000`)
  - `max_cost_usd_per_task` (`float`, `0.01 <= v <= 5000.0`)
  - `max_tokens_per_task` (`int`, `1000 <= v <= 500_000_000`)
  - `max_concurrency` (`int`, `1 <= v <= 32`)
- **Resolution:**
  - `BudgetManager.get_project_limit_overrides(project_id) -> dict[str, Any]`
  - `BudgetManager.set_project_limit_overrides(project_id, overrides) -> dict[str, Any]` (merges valid fields; rejects unknown/invalid fields with `ValueError`)
  - `BudgetManager.reset_project_limit_overrides(project_id) -> None` (stores `"{}"`)
  - `BudgetManager.effective_policy(project_id, base: BudgetPolicy) -> BudgetPolicy`
  - `BudgetManager.effective_concurrency(project_id, base: int) -> int`
  - `BudgetManager.check_allowed(...)` and `acquire_slot(...)` apply effective overrides while enforcing `self.global_limits` independently as a hard ceiling.

### 2. Unified Dialog Storage (`autofixer/observability/store.py`)
- **Schema:**
  ```sql
  CREATE TABLE IF NOT EXISTS dialog_messages (
      message_id TEXT PRIMARY KEY,
      project_id TEXT NOT NULL,
      task_key TEXT NOT NULL DEFAULT '',
      run_id TEXT NOT NULL DEFAULT '',
      role TEXT NOT NULL,           -- 'operator' | 'assistant' | 'system'
      author TEXT NOT NULL DEFAULT '',
      mode TEXT NOT NULL DEFAULT 'note', -- 'chat' | 'note' | 'note_and_requeue' | 'intake'
      content TEXT NOT NULL,
      synced_to_tracker INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL
  );
  CREATE INDEX IF NOT EXISTS idx_dialog_scope ON dialog_messages(project_id, task_key, created_at);
  ```
- **Sanitization:** Reject any message where `contains_secrets(text)` is True (`ValueError` → HTTP `400`); redact PII with `redact_text` before persisting, posting to tracker, or sending to LLM.
- **Worker Context Injection (`autofixer/workflows/engine.py`):** After `task` PII redaction in `WorkflowEngine.execute`, load recent operator notes (`role='operator'`, `mode IN ('note', 'note_and_requeue')`, last 10) for `(profile.id, task.key)` and append deduplicated `[Operator note]: <content>` entries into `task.comments`.

### 3. Dialog Service & Read-Only LLM Grounding (`autofixer/control/service.py`, `autofixer/cli.py`)
- Add optional dependencies to `ControlService.__init__`:
  - `task_sync_handler: Callable[[str, str], dict[str, Any]] | None = None`
  - `task_comment_handler: Callable[[str, str, str, bool], dict[str, Any]] | None = None`
  - `router: ModelRouter | None = None` (wired from `optional_router` in `autofixer/cli.py`).
- **Read-only AI `chat`:** Builds a bounded, redacted prompt (≤ 12 KB) grounded in the target task (metadata, summary, last 12 events, attempts, diff excerpt ≤ 3 KB, last 10 dialog messages) or target project (budgets/usage, repos, last poll, sprint, last 10 project events, task counts + top 10 non-done tasks, last 10 dialog messages). Invokes `router.invoke(...)` using the project's fast/triage tier (non-agentic single-turn structured reply with schema `{"reply": "string"}`, `stage="dialog_chat"`), recording usage with full model attribution in `budget_usage`. If `router is None`, raises `ValueError("LLM router is not configured on control server (pass --models)")`.

### 4. External Tracker Board-Status Sync & Effective Task State (`autofixer/observability/store.py`, `autofixer/cli.py`, `autofixer/control/service.py`)
- **Schema:** Add `board_status TEXT NOT NULL DEFAULT ''` and `board_synced_at TEXT NOT NULL DEFAULT ''` columns to `runs` (auto-migrated via `ALTER TABLE`).
- **Effective state vs last run outcome (`resolve_effective_task_state`):**
  Every task item returned by `GET /api/v1/tasks` and `GET /api/v1/tasks/{pid}/{tk}` separates `last_run_status` (exact status of the latest run row) from `effective_status` and `status_group` (`active`, `queued`, `attention`, `problem`, `done`), evaluated in strict priority order:
  1. `last_run_status == "running"` → `("running", "active")`
  2. `board_status.lower() in TERMINAL_BOARD_STATUSES` → `("closed_externally" if last_run_status not in ("merged", "already_done") else last_run_status, "done")`
  3. `last_run_status in ("merged", "already_done")` → `(last_run_status, "done")`
  4. `has_pending_approval` or `last_run_status == "awaiting_approval"` → `("awaiting_approval", "attention")`
  5. `last_run_status == "published"` → `("published", "attention")`
  6. `board_status.lower() == profile.tracker.review.lower()` (when non-empty) → `("in_review", "attention")`
  7. `last_run_status == "budget_exhausted"`: check live daily budget headroom via `BudgetManager.effective_policy` (project daily cost/tokens and global daily cost/tokens). If still exhausted → `("budget_exhausted", "problem")`; if budget headroom is now available and (`board_status == ""` or `board_status.lower() == profile.tracker.todo.lower()`) → `("queued", "queued")`.
  8. `board_status.lower() == profile.tracker.todo.lower()` (when non-empty, e.g., returned to `TO DO` externally or via `note_and_requeue`) → `("queued", "queued")`
  9. `last_run_status in ("approved", "skipped_type")` → `(last_run_status, "done")`
  10. Otherwise (`failed`, `rejected`, `needs_info`, `needs_human`, `paused`, etc.) → `(last_run_status, "problem")`.
- **Backward compatibility:** `status` remains on each task object (`last_run_status` is also explicitly provided, while UIs render `effective_status` as the primary badge and show `last_run_status` + `board_status` as secondary context whenever they differ). `status_counts` gains the `"queued"` bucket (`all`, `active`, `queued`, `attention`, `problem`, `done`).
- **Sync cadence:** In `_run_poll_cycle` (`autofixer/cli.py`), sync pending tasks with zero extra calls, then query `store.list_tasks_for_board_sync(limit=40)` (non-running tasks not yet in `TERMINAL_BOARD_STATUSES`) and sync via `adapter.get_task(tk)`. Also expose `POST /api/v1/tasks/{project_id}/{task_key}/sync` (`control` scope) for immediate single-task refresh.

### 5. Cost Analytics Ledger & Query (`autofixer/observability/store.py`, `autofixer/core/budgets.py`, `autofixer/llm/router.py`, `autofixer/control/service.py`)
- **Schema:** Add additive columns to `budget_usage` (auto-migrated via `ALTER TABLE`):
  - `model TEXT NOT NULL DEFAULT ''`
  - `provider TEXT NOT NULL DEFAULT ''`
  - `tier TEXT NOT NULL DEFAULT ''`
  - `stage TEXT NOT NULL DEFAULT ''`
  - `input_tokens INTEGER NOT NULL DEFAULT 0`
  - `output_tokens INTEGER NOT NULL DEFAULT 0`
  - Index `idx_budget_day_model ON budget_usage(day, model)`.
- **Attribution:** `ModelRouter.invoke` passes `model=tier.model`, `provider=tier.provider`, `tier=tier.name`, `stage=stage`, `input_tokens=result.input_tokens`, `output_tokens=result.output_tokens` to `BudgetManager.record_usage(...)` -> `store.add_budget_usage(...)`.
- **Query (`GET /api/v1/costs`):**
  - Query params: `period` (`today` | `7d` | `30d` | `all`, default `7d`), optional `project_id`.
  - Date filter: `today` → `day = today`; `7d` → `day >= today - 6d`; `30d` → `day >= today - 29d`; `all` → no day filter.
  - Aggregations in SQLite (`StateStore.get_cost_analytics(since_day=..., project_id=...)`):
    - `totals`: `cost_usd`, `tokens`, `input_tokens`, `output_tokens`, `calls`, `tasks_count`, `projects_count`
    - `by_model`: grouped by `(model, provider, tier)` (empty `model` labeled `"(legacy)"` with `legacy: true`), sorted by `cost_usd DESC`
    - `by_task`: `budget_usage` LEFT JOIN latest `runs` per `run_id`, grouped by `(project_id, task_key)` (rows with unmatched `run_id` grouped under `(project_id, "(system/other)")`), returning `project_id`, `task_key`, `task_title`, `status`, `cost_usd`, `tokens`, `calls`, sorted by `cost_usd DESC` (top 50)
    - `by_project`: grouped by `project_id`, enriched with effective `daily_cost_usd` limit when configured, sorted by `cost_usd DESC`
    - `by_day`: grouped by `day`, ordered `day DESC` (up to 30 days)

### 6. HTTP Routes (`autofixer/control/http.py`)
- `POST /api/v1/projects/{project_id}/limits` (`control`, `Idempotency-Key`)
- `GET /api/v1/projects/{project_id}/messages` (`read`)
- `POST /api/v1/projects/{project_id}/messages` (`control`, `Idempotency-Key`)
- `GET /api/v1/tasks/{project_id}/{task_key}/messages` (`read`)
- `POST /api/v1/tasks/{project_id}/{task_key}/messages` (`control`, `Idempotency-Key`)
- `POST /api/v1/tasks/{project_id}/{task_key}/sync` (`control`, `Idempotency-Key`)
- `GET /api/v1/costs` (`read`)
- Register all 7 routes in `build_openapi_spec()`.

### 7. Three-Tab UI & Modals (Herdr & Web UI)
- **Herdr (`clients/herdr-mod/main.js`):**
  - Top tabs: **`Задачи`** | **`Проекты`** | **`Расходы`**.
  - `props()?.dialog`:
    - `"limits"`: modal (`420×440`) with 5 `InputState`/`Input` fields (`daily_cost_usd`, `daily_tokens`, `max_cost_usd_per_task`, `max_tokens_per_task`, `max_concurrency`), `Сохранить`, `Сбросить`.
    - `"task"`: modal (`540×560`) with scrollable thread, `InputState`/`Input`, buttons `Спросить AI`, `Добавить инфо`, `Инфо + в работу`.
    - `"project"`: modal (`540×560`) with scrollable thread, `InputState`/`Input`, buttons `Спросить AI`, `Заметка`, `В идеи/тикет`.
  - **Расходы** tab: period chips (`Сегодня`, `7д`, `30д`, `Всё`), project filter chips, dimension chips (`Модели`, `Задачи`, `Проекты`), KPI header, and compact ranked rows with `$cost`, `%`, tokens, and calls.
- **Web UI (`autofixer/control/web/{index.html,app.js,style.css}`):**
  - Top tabs: **`Задачи`** | **`Проекты`** | **`Расходы`**.
  - Reusable modal (`#modalBackdrop` + `#modalBox`) for Limits editor, Task Dialog, and Project Dialog.
  - **Расходы** tab: period selector, project filter, KPI summary cards, and multi-column/tabbed tables for **По моделям**, **По задачам**, **По проектам**, and **По дням** with visual share bars.

## Risks / Trade-offs

- **AI `chat` latency:** Single-turn LLM replies may take 5–20s. → **Mitigation:** `ThreadingHTTPServer` handles concurrent requests; Herdr raises curl timeout to 45s for `chat` calls while regular refreshes stay at 8s.
- **Historical `budget_usage` lacks model names:** Existing 1,119 rows have `model = ''`. → **Mitigation:** Label them honestly as `(до учёта моделей)` in `by_model` while recording exact model/provider/tokens on every new call.
- **Live `autofixer-control.service` needs `--models` for AI chat:** → **Mitigation:** Add `--models %h/.config/autofixer/models.toml` to local service unit on deployment; non-chat dialog modes (`note`, `note_and_requeue`, `intake`) always work even without `--models`.

## Migration Plan

1. SQLite migrations (`runs.board_status`, `runs.board_synced_at`, `budget_usage` attribution columns, `dialog_messages` table) are strictly additive and automatic on startup.
2. All new HTTP routes and fields are backward-compatible.
3. On local deployment, update `~/.config/systemd/user/autofixer-control.service` to pass `--models %h/.config/autofixer/models.toml`, reload/restart `autofixer-control`, sync `clients/herdr-mod/main.js` to `~/.config/herdr-app/mods/autofixer-panel/main.js`, and verify with `herdr-app check` + live `herdr-app shot`.
