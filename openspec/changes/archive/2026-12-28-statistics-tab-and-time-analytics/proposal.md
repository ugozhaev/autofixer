# Proposal

## Why

The current third tab in Autofixer («Расходы» / `GET /api/v1/costs`) only shows raw LLM spend and token counts. Operators cannot see how much active time runs and tasks actually take, average cost and duration per task or project, success/failure outcomes, or how much time and budget go to failed runs versus merged fixes or interactive dialogs.

## What Changes

- **Run & LLM execution time instrumentation (SQLite `state.db`):**
  - Add additive columns `started_at`, `finished_at`, and `duration_seconds` to `runs`, and `duration_ms` to `budget_usage` (with automatic idempotent `ALTER TABLE` migration).
  - Measure active execution wall time in `BugfixEngine.execute(...)` (accumulating active worker execution without counting human wait time in `awaiting_approval` or post-publish PR review), and flush authoritative `tokens_used`/`cost_usd` from `budget_usage` on terminal/error exits so aborted runs do not under-report cost.
  - Measure LLM call wall-clock latency (`duration_ms`) in `ModelRouter.invoke(...)` and propagate workflow `stage` tags into `budget_usage` entries where available.
  - Provide honest, gap-aware historical duration estimation for pre-migration runs (derived from execution-stage `events` and non-dialog `budget_usage` timestamps, excluding post-run events like `pr_merged`/`pr_conflict`/`task_dialog` and splitting multi-hour approval gaps) and expose `duration_estimated` metadata so historical estimates are never conflated with exact measurements.
- **Unified Statistics API (`GET /api/v1/stats`, backwards-compatible `GET /api/v1/costs`, and MCP tool `autofixer_stats`):**
  - Extend `StateStore` and `ControlService` analytics to combine the `budget_usage` cost ledger with `runs` and `dialog_sessions` over the selected period (`today`, `7d`, `30d`, `all`) and optional `project_id`.
  - Add `GET /api/v1/stats` (`read` scope) and keep `GET /api/v1/costs` returning the same backwards-compatible superset payload (preserving all existing fields and adding time, per-task/per-project averages, run/task outcome counts, success rate, dialog totals, `by_status`, and `by_stage` breakdowns).
  - Expose read-only MCP tool `autofixer_stats` with `period` and optional `project_id`.
  - Include `duration_seconds` on task summaries (`GET /api/v1/tasks`) and run attempt entries (`GET /api/v1/tasks/{project_id}/{task_key}`).
- **Rename «Расходы» tab to «Статистика» across Web UI (Telegram Mini App) and Herdr mod:**
  - Rename the third tab label to **«Статистика»** while keeping the compact daily spend pill in the tab button.
  - Upgrade the KPI strip to show **Расход** (total, avg per task, interactive dialogs), **Время работы** (total active execution time, avg per task & per attempt), **Задачи и результат** (tasks, runs, completed count & success rate, failures), and **Токены и вызовы** (total tokens, in/out, calls).
  - Support five breakdown views in both Web UI and Herdr mod: **Проекты**, **Задачи**, **Модели**, **Дни**, and **Статусы** (with a metric toggle between **Расход ($)** and **Время** for sorting and bar scaling, plus per-project and per-task average cost/duration metrics).
  - Display formatted execution duration on task cards/attempt history in task detail views.

### Out of Scope / Deferred

- External BI / Grafana / ClickHouse SQL dashboards or CSV/PDF export (remains deferred to a later change).
- Changing billing/pricing formulas or budget enforcement thresholds (`BudgetManager` limits stay untouched).
- Removing or breaking `GET /api/v1/costs` (kept as a full backwards-compatible alias).

## Capabilities

### New Capabilities

_(None — all requirements extend the existing `control-api-and-interfaces` capability.)_

### Modified Capabilities

- `control-api-and-interfaces`: Extend analytics contract (`GET /api/v1/stats`, backwards-compatible `GET /api/v1/costs`, MCP `autofixer_stats`), add run/LLM execution duration instrumentation and honest historical attribution, and evolve the **Costs** tab into the **Statistics** («Статистика») tab across Web UI / Telegram Mini App and Herdr mod.

## Impact

- **Storage & core:** `autofixer/observability/store.py`, `autofixer/core/budgets.py`, `autofixer/llm/router.py`, `autofixer/workflows/engine.py`.
- **Control API & MCP:** `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/control/mcp.py`.
- **Clients / UI:** `autofixer/control/web/index.html`, `autofixer/control/web/app.js`, `autofixer/control/web/style.css`, `clients/herdr-mod/main.js`.
- **Tests:** `tests/core/test_lease_and_budgets.py`, `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`, `tests/workflows/test_bugfix_engine.py`, `tests/test_repo_hygiene.py`.
