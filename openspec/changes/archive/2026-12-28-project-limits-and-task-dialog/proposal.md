# Proposal

## Why

Five operational gaps remain in the Autofixer control panels:
1. Operators cannot adjust per-project spending or concurrency limits from the Web UI or Herdr panel without editing external TOML profiles and restarting services.
2. Operators have no dialog inside a task to supply additional context, answer `needs_info` questions, requeue a task with instructions, or discuss that specific task's failures, plan, or diff.
3. Operators have no dialog inside a project to discuss project health, budget burn, or repo/sprint status with AI, leave project notes, or submit a scoped intake idea/ticket directly from the Projects tab.
4. Task statuses in the feed only reflect local SQLite `runs` and never synchronize external board changes — if an external agent or developer closes a ticket on the tracker (`DONE` / `closed`), moves columns, or edits the title, the panel stays stuck on the old local status.
5. Operators have no cost analytics view broken down by **models**, **tasks**, and **projects** (and `budget_usage` does not yet record `model`/`provider`/`tier`/`input_tokens`/`output_tokens` per LLM call).

## What Changes

- **Runtime Per-Project Limit Overrides (`autofixer/core/budgets.py`, `autofixer/control/service.py`, `autofixer/control/http.py`):**
  - Store authenticated operator numeric limit overrides in SQLite `runtime_flags` (`limits:project:<project_id>`) without mutating external TOML profile files or exposing security-sensitive profile fields (`edit_paths`, `verify_commands`, `forbidden_paths`, `mode`).
  - Supported overridable fields: `daily_cost_usd`, `daily_tokens`, `max_cost_usd_per_task`, `max_tokens_per_task`, and `max_concurrency` (validated positive finite bounds; global limits remain an independent hard ceiling enforced by `BudgetManager`).
  - `BudgetManager` resolves effective project limits dynamically from SQLite on every `check_allowed` / `acquire_slot`, so changes take effect immediately across `autofixer-control` and `autofixer-worker`.
  - Add `POST /api/v1/projects/{project_id}/limits` (`control` scope, `Idempotency-Key`, supports partial/full overrides or `{"reset": true}`) and expose effective `budgets`, profile baseline `default_budgets`, and `limits_overridden` in `GET /api/v1/projects[/{id}]`.
- **Per-Task and Per-Project Dialog Threads (`autofixer/observability/store.py`, `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/workflows/engine.py`, `autofixer/cli.py`):**
  - Add SQLite table `dialog_messages(message_id, project_id, task_key, run_id, role, author, mode, content, synced_to_tracker, created_at)` storing sanitized operator messages and read-only AI replies (`task_key != ''` for task threads, `task_key == ''` for project threads).
  - Add **Task Dialog** endpoints `GET /api/v1/tasks/{project_id}/{task_key}/messages` (`read` scope) and `POST /api/v1/tasks/{project_id}/{task_key}/messages` (`control` scope, `Idempotency-Key`) with modes `chat` (read-only LLM Q&A over sanitized task context), `note` (save + tracker comment), and `note_and_requeue` (save + tracker comment + release quarantine + transition to `todo`). Inject persisted operator task notes into `WorkflowEngine` task context on subsequent runs.
  - Add **Project Dialog** endpoints `GET /api/v1/projects/{project_id}/messages` (`read` scope) and `POST /api/v1/projects/{project_id}/messages` (`control` scope, `Idempotency-Key`) with modes `chat` (read-only LLM Q&A over project budgets/repos/sprint/events/task summary), `note`, and `intake` (scoped `submit_intake`).
- **External Tracker Board-Status Sync & Effective Task State (`autofixer/observability/store.py`, `autofixer/cli.py`, `autofixer/control/service.py`, `autofixer/control/http.py`):**
  - Add additive `board_status` and `board_synced_at` columns to SQLite `runs`.
  - Sync live `board_status`, redacted `task_title`, and `ticket_url` from tracker adapters during `_run_poll_cycle` and on-demand via `POST /api/v1/tasks/{project_id}/{task_key}/sync` (`control` scope).
  - Separate **effective task completion state** (`effective_status` + `status_group`) from raw **last run outcome** (`last_run_status` / `status`):
    - Local active run (`running`) → `active` (`в работе: <stage>`).
    - Externally closed on tracker (`board_status` in terminal done set) or `merged` / `already_done` → `done` (`закрыто` / `смёржено` / `готово`), even if the last local run failed.
    - Pending approval, `awaiting_approval`, `published` PR, or tracker `review` column → `attention` (`аппрув` / `PR готов` / `на ревью`).
    - Tracker in `todo` column with available budget headroom (including tasks whose previous run hit `budget_exhausted`, `failed`, or `needs_info` after limits were raised or ticket was requeued) → `queued` (`в очереди`).
    - Only tasks with an active budget block (`budget_exhausted` while effective daily budget is still exhausted) or unresolved failure/rework remain in `problem`.
  - Expose `effective_status`, `last_run_status`, `board_status`, and the `queued` counter in `status_counts` (`all`, `active`, `queued`, `attention`, `problem`, `done`).
- **Cost Analytics by Models, Tasks, and Projects (`autofixer/observability/store.py`, `autofixer/core/budgets.py`, `autofixer/llm/router.py`, `autofixer/control/service.py`, `autofixer/control/http.py`):**
  - Add additive columns `model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens` to SQLite `budget_usage` (auto-migrated via `ALTER TABLE`) and record them on every `ModelRouter.invoke` / `BudgetManager.record_usage` call. Historical rows without a model tag are reported honestly under `(legacy / до учёта моделей)` rather than fabricated.
  - Add `GET /api/v1/costs` (`read` scope, query params `period=today|7d|30d|all`, optional `project_id`) returning totals (`cost_usd`, `tokens`, `input_tokens`, `output_tokens`, `calls`, `tasks_count`) and sorted breakdowns `by_model`, `by_task`, `by_project`, and `by_day`.
- **UI Upgrades in Herdr Desktop Mod and Web UI (`clients/herdr-mod/main.js`, `autofixer/control/web/{index.html,app.js,style.css}`):**
  - Expand top navigation to three cleanly separated tabs: **`Задачи`** | **`Проекты`** | **`Расходы`**.
  - **Задачи:** live `board_status` pill, `Синхр.` button, and **Диалог** modal (`Спросить AI`, `Добавить инфо`, `Инфо + в работу`).
  - **Проекты:** effective limits + override badge, **Лимиты** modal (edit/reset numeric caps), and **Диалог** modal (`Спросить AI`, `Заметка`, `Создать идею/тикет`).
  - **Расходы:** period selector (`Сегодня`, `7д`, `30д`, `Всё`), optional project filter, KPI totals, and breakdown views **По моделям**, **По задачам**, **По проектам** (plus daily trend in Web UI) with share bars.

## Out of Scope / Deferred

- **Editing non-numeric profile rules (`edit_paths`, `verify_commands`, `forbidden_paths`, repos, trackers) from the UI:** Strictly prohibited by the trusted-profile security invariant.
- **Agentic code-editing execution inside task/project chat:** Chat modes are strictly read-only Q&A/analysis; code changes execute only via the standard isolated worker pipeline.
- **Retroactively guessing model attribution for legacy `budget_usage` rows recorded before this schema change:** Legacy rows are grouped transparently as untracked/legacy model cost.

## Capabilities

### New Capabilities
<!-- None — extends existing control-api-and-interfaces capability -->

### Modified Capabilities
- `control-api-and-interfaces`: Add authenticated per-project runtime limit overrides, per-task and per-project sanitized dialog endpoints, external tracker board-status synchronization, multi-dimensional cost analytics (`GET /api/v1/costs` by model/task/project/day with per-call model attribution), and three-tab (`Задачи` | `Проекты` | `Расходы`) UI support in Web UI and Herdr desktop mod.

## Impact

- **Budgets, Router & Storage:** `autofixer/core/budgets.py`, `autofixer/llm/router.py`, `autofixer/observability/store.py` (additive `runs` and `budget_usage` columns, new `dialog_messages` table, runtime limit flags).
- **Control Service, HTTP, CLI & Workflow:** `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/cli.py`, `autofixer/workflows/engine.py`.
- **Interfaces:** `clients/herdr-mod/main.js` (plus `~/.config/herdr-app/mods/autofixer-panel/main.js`), `autofixer/control/web/{index.html,app.js,style.css}`.
- **Tests:** `tests/core/test_lease_and_budgets.py`, `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`.
