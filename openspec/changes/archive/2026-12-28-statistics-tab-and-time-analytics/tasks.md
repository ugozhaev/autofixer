# Tasks

## 1. Echelon 1 — SQLite Timing Schema, Run/LLM Instrumentation & Statistics Engine

- [x] 1.1 Add additive SQLite columns (`runs.started_at`, `runs.finished_at`, `runs.duration_seconds`, `budget_usage.duration_ms`) with idempotent `ALTER TABLE` migration in `autofixer/observability/store.py`, plus `finalize_run_metrics(...)` and `duration_ms` support in `add_budget_usage(...)` / `BudgetManager.record_usage(...)`; verify migration and accumulation behavior with unit tests in `tests/core/test_lease_and_budgets.py` inside Docker.
- [x] 1.2 Instrument active execution timing and ledger spend flushing in `BugfixEngine.execute(...)` (`autofixer/workflows/engine.py`) via `finally:` (excluding human wait intervals across approval pauses/PR merge) and record `duration_ms` + default stage tags in `ModelRouter.invoke(...)` / `invoke_triage(...)` (`autofixer/llm/router.py`, workflow callers); verify with unit tests in `tests/workflows/test_bugfix_engine.py` and `tests/llm/test_llm_router_and_vpn.py` inside Docker.
- [x] 1.3 Implement `StateStore.get_statistics(...)` (and keep `get_cost_analytics(...)` as a backwards-compatible alias) combining `budget_usage`, `runs`, `dialog_sessions`, and gap-segmented historical duration estimation (excluding post-run/dialog timestamps) to produce `totals`, `by_project`, `by_task`, `by_model`, `by_day`, `by_status`, and `by_stage`; verify exact vs estimated duration, zero-cost runs, dialog separation, legacy buckets, and project filtering with tests in `tests/core/test_lease_and_budgets.py` inside Docker.

## 2. Echelon 2 — Control Service, HTTP API (`GET /api/v1/stats` & `/api/v1/costs`), Task Duration & MCP

- [x] 2.1 Add `ControlService.get_statistics(...)` (keeping `get_cost_analytics(...)` as alias), expose `total_duration_seconds` / `latest_duration_seconds` on `GET /api/v1/tasks` and per-attempt `duration_seconds` on `GET /api/v1/tasks/{project_id}/{task_key}`, wire `GET /api/v1/stats` alongside `GET /api/v1/costs` in `autofixer/control/http.py` and OpenAPI 3.1 spec, and add read-only MCP tool `autofixer_stats` in `autofixer/control/mcp.py`; verify HTTP scope checks, payload parity, OpenAPI presence, and MCP tool behavior in `tests/control/test_control_api.py` and `tests/control/test_web_and_mcp.py` inside Docker.

## 3. Echelon 3 — «Статистика» Tab & Time Display in Web UI (Telegram Mini App) and Herdr Mod

- [x] 3.1 Evolve the third tab in Web UI (`autofixer/control/web/index.html`, `app.js`, `style.css`) from «Расходы» to «Статистика» (supporting `?tab=stats` and legacy `?tab=costs`), adding 4 KPI cards (spend, active time, tasks/outcomes, tokens/calls), 5 dimensions (Проекты, Задачи, Модели, Дни, Статусы), Cost vs Time metric toggle, clickable task rows, and formatted execution duration on task detail/attempts; verify JS syntax (`node --check`) and Web UI assertions in `tests/control/test_web_and_mcp.py` inside Docker.
- [x] 3.2 Evolve the third tab in Herdr desktop mod (`clients/herdr-mod/main.js`) from «Расходы» to «Статистика» with parity across KPI summary, 5 dimensions (Проекты, Задачи, Модели, Дни, Статусы), Cost vs Time metric toggle, formatted duration on task detail/attempts, and updated tooltips/context prompts; verify via `herdr-app check` / `node --check` and `tests/control/test_web_and_mcp.py` inside Docker.
- [x] 3.3 Run full Docker verification (`bash check.sh all`), confirm `test_repo_hygiene.py` reports 0 leaks, and update `STATE.md` (`<= 100` lines).

## Workflow follow-up

- Archive `statistics-tab-and-time-analytics` via `openspec archive statistics-tab-and-time-analytics --yes` after full verification passes.
