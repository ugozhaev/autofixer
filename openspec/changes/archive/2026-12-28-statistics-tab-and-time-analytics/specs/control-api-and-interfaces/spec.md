# control-api-and-interfaces Delta Specification

## MODIFIED Requirements

### Requirement: Multi-dimensional cost analytics by model, task, project, and day
The ledger, run store, and Control API SHALL record `model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens`, and `duration_ms` on LLM usage entries and expose `GET /api/v1/stats`, backwards-compatible `GET /api/v1/costs` (`read` scope, `period=today|7d|30d|all`, optional `project_id`), and MCP tool `autofixer_stats`. Responses SHALL return cost, token, duration, outcome, average, and dialog totals plus breakdowns by project, task, model, day, status, and stage, labeling untagged legacy rows honestly.

#### Scenario: Cost analytics breaks down spend by model, task, and project
- **WHEN** multiple workflow runs and LLM invocations occur across two models, two tasks, and two projects (including completed and failed outcomes) and a `read`-scoped client requests `GET /api/v1/stats?period=7d` or `GET /api/v1/costs?period=7d`
- **THEN** both endpoints return exact totals (cost, tokens, calls, runs, tasks, completed/failed counts, success rate, active duration, per-task/per-run averages, and separated dialog totals) alongside `by_model`, `by_task`, `by_project`, `by_day`, `by_status`, and `by_stage` breakdowns, and filtering with `project_id=proj-a` scopes totals and all breakdowns strictly to `proj-a`

#### Scenario: Legacy usage rows without model tags are preserved transparently
- **WHEN** `budget_usage` contains historical rows with empty `model`, empty `stage`, or zero `duration_ms`
- **THEN** `GET /api/v1/stats` and `GET /api/v1/costs` include their cost and tokens in totals and project/task/day breakdowns and group them under explicit legacy buckets in `by_model` and `by_stage`

#### Scenario: Zero-cost runs in period are still reflected in run, status, and duration statistics
- **WHEN** a workflow run completes with zero LLM spend (such as a `skipped_type`, `rejected`, or `paused` run) within the requested period
- **THEN** `GET /api/v1/stats` counts it in `totals.runs_count`, `by_project`, `by_day`, and `by_status` without distorting cost ledger totals

#### Scenario: Read-only MCP tool returns statistics and rejects invalid periods
- **WHEN** a client invokes MCP tool `autofixer_stats` with `{"period": "7d", "project_id": "proj-a"}`
- **THEN** the MCP server returns the scoped statistics payload; invalid `period` values return an error response without mutating state

### Requirement: Limit editor, task/project dialogs, and cost analytics tab in Web UI and Herdr mod
Both the built-in Web UI (including Telegram Mini App) and the Herdr desktop mod SHALL expose three separated tabs (**Tasks** / «Задачи», **Projects** / «Проекты», **Statistics** / «Статистика»), providing a per-project limit editor and project dialog in **Projects**, task dialog, execution duration, and live `board_status` sync in **Tasks**, and period/project-filtered KPIs, five breakdowns (Projects, Tasks, Models, Days, Statuses), averages, and a Cost-vs-Time metric toggle in **Statistics**.

#### Scenario: Operator navigates dialogs and cost breakdowns in Herdr and Web UI
- **WHEN** an operator opens the Limits or Dialog modal on a project, opens the Dialog modal on a task, or switches to the **Статистика** tab, toggles between Cost and Time metrics, and browses Projects/Tasks/Models/Days/Statuses breakdowns
- **THEN** both the Herdr mod and the Web UI preserve Limits and Dialog workflows without regressions, display the renamed **Статистика** tab (retaining the daily spend badge) with cost, active duration, per-task/per-project averages, and completion rates, and maintain tab and selection state

## ADDED Requirements

### Requirement: Execution duration instrumentation and historical timing attribution
The workflow engine, LLM router, and state store SHALL record `started_at`, `finished_at`, and active `duration_seconds` on `runs` and `duration_ms` on `budget_usage`, flushing authoritative ledger spend on terminal or error exits. Active run duration SHALL exclude human wait intervals (approval pauses, PR review waits, and subsequent dialogs). Pre-migration runs without `duration_seconds` SHALL use a gap-segmented historical fallback flagged via `duration_estimated` metadata.

#### Scenario: Active execution duration excludes approval wait and post-publish PR merge delay
- **WHEN** a run executes for 30 seconds, pauses in `awaiting_approval` for 2 hours, resumes and publishes after 45 seconds, and is later merged 3 hours after publication
- **THEN** the run's recorded `duration_seconds` reflects only the active execution time (~75 seconds) rather than the 5+ hour calendar span, and `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` report that active duration

#### Scenario: Historical run timing excludes post-run events and dialog chats
- **WHEN** a legacy run has `duration_seconds = 0` in SQLite, execution events spanning 120 seconds, and a `pr_merged` event or `dialog_chat` usage record logged 4 hours later under the same `run_id`
- **THEN** the historical fallback estimator ignores post-run and dialog timestamps, computes ~120 seconds for the run, and flags it in `duration_estimated_runs` / `duration_estimated: true`

#### Scenario: Failed or aborted run preserves authoritative ledger spend
- **WHEN** a workflow run records LLM usage in `budget_usage` and exits with `failed` or an unexpected error before final summary assembly
- **THEN** the state store persists the run's active `duration_seconds`, `finished_at`, and at least the ledger's recorded `tokens_used` and `cost_usd` without exposing secrets or PII
