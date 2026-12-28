# Proposal

## Why

The current Web UI and Herdr desktop panel display flat lists of recent runs (`limit=8` in Herdr, `limit=20` in Web UI) mixed with raw JSON status dumps and detached approvals/events. When a single task accumulates multiple retry versions, it crowds out other tasks from the list; task titles, active pipeline stages, per-project daily spend, and last-poll queues are missing; and inspecting a specific task or project requires digging through raw events or JSON.

Organizing both interfaces into a dedicated **Tasks** feed (with top status summary, project/status/type filters, sorting, and click-through task details) plus a separate **Projects** tab (strictly focused on project state, budgets, repositories, sprints, and controls — unrelated to the task list) makes daily operations immediately readable and actionable.

## What Changes

- **Sanitized task metadata in SQLite `runs` (`autofixer/observability/store.py`, `autofixer/workflows/engine.py`):**
  - Add additive `task_title` and `ticket_url` columns to `runs` (auto-migrated via `ALTER TABLE` on existing databases).
  - Persist redacted `task_title` and validated `http(s)` `ticket_url` only after secret-rejection checks pass; reject/strip unsafe URL schemes and secrets at the storage boundary.
- **Aggregated Task Feed, Enriched Projects, and Sprint HTTP Endpoints (`autofixer/control/service.py`, `autofixer/control/http.py`):**
  - Add `GET /api/v1/tasks` (and `GET /api/v1/tasks/{project_id}/{task_key}`): groups runs by `(project_id, task_key)` into one task entry with latest run metadata, `attempts_count`, `total_cost_usd`, `total_tokens`, `current_stage` (latest event stage/state for active runs), `pending_approval` (if any), and full `status_counts` across the database (both raw statuses and operator status buckets: `active`, `attention`, `problem`, `done`). Supports `project_id`, `status_group`/`status`, `work_type`, `q` (search), `sort` (`attention`, `updated`, `cost`, `attempts`), and `limit`.
  - Enrich `GET /api/v1/projects` (and `GET /api/v1/projects/{project_id}`): include per-project daily spend (`daily_cost_usd`, `daily_tokens`) from `budget_usage`, `active_runs` count, `last_poll` metadata (timestamp, `pending` count, `keys`) from recent `board_poll` events, and sprint summary when configured.
  - Expose `GET /api/v1/sprints` (`read` scope) and `POST /api/v1/sprints/refill` (`control` scope, idempotent) backed by the existing `ControlService.get_sprint_status` / `refill_sprint` methods, and register all new routes in OpenAPI 3.1 (`/openapi.json`).
- **Two-tab Task Feed & Projects UI in Herdr Desktop Mod (`clients/herdr-mod/main.js`):**
  - Fixed global header (`ACTIVE`/`PAUSED`, global daily cost/limit, active slots, `Refresh`, `Poll`, `Pause`/`Resume`) and two-tab switcher (`Задачи` | `Проекты`).
  - **Tab 1 — Задачи:** clickable top status-summary counters (`Все`, `В работе`, `Нужно действие`, `Проблемы`, `Готово`), project filter chips, sort selector (`Внимание`, `Свежие`, `Стоимость`, `Попытки`), compact task feed cards (key, title, status/current stage, project, work type, attempts badge, cost, relative time, 1-line summary), and click-through inline task detail screen (`← Назад`, contextual Approve/Reject, clickable/copyable PR links, two-step Merge PRs, quarantine release, stage timeline, attempt history switcher, and inline scrollable Diff view).
  - **Tab 2 — Проекты (project-only, no task list):** project cards with active/paused status, tracker/mode badges, daily budget progress, repo count, and per-project `Pause`/`Resume`; click-through inline project detail screen with full budget limits/usage, per-repo `base` + `delivery` list, active sprint summary + `Refill` button, and last `board_poll` timestamp/queue.
- **Matching Two-tab Master-Detail Web UI (`autofixer/control/web/index.html`, `app.js`, `style.css`):**
  - Same two-tab structure (`Задачи` | `Проекты`), status-summary counters, project/type filters, text search, and sorting, rendered in a responsive master-detail split layout (feed on the left, sticky detail pane on the right with `Обзор / Таймлайн / Diff` tabs for tasks and full project inspector for projects), preserving live SSE updates, Quick Intake drawer/modal, and two-step Merge PRs without resetting the currently selected item.

## Out of Scope / Deferred

- **Live board column mirror (unstarted tickets that have zero runs in SQLite):** Deferred to a future change; the task feed covers all tasks tracked in `runs` (and `approvals`), while last `board_poll` pending queue keys appear in Project details.
- **Editing project TOML profiles or budgets from the UI:** Strictly out of scope by security invariant (trusted operator profiles remain read-only from the UI/API).
- **Telegram / MCP schema changes:** Existing Telegram commands and MCP tools remain untouched and fully compatible.

## Capabilities

### New Capabilities
<!-- None — extends existing control-api-and-interfaces capability -->

### Modified Capabilities
- `control-api-and-interfaces`: Add aggregated task-feed queries, enriched project status and sprint HTTP routes, sanitized task title/URL persistence on runs, and two-tab (Tasks feed with status summary/filters/sorting + separate Projects tab) master-detail UX across Web UI and Herdr desktop mod.

## Impact

- **Storage & Workflow:** `autofixer/observability/store.py` (additive `runs` columns + aggregation queries), `autofixer/workflows/engine.py` (pass redacted `task_title` and validated `ticket_url`).
- **Control Service & HTTP/OpenAPI:** `autofixer/control/service.py`, `autofixer/control/http.py` (backward-compatible additions; existing `/api/v1/status`, `/api/v1/runs`, `/api/v1/projects`, `/api/v1/approvals` remain compatible).
- **Interfaces:** `clients/herdr-mod/main.js` (plus local live deployment copy under `~/.config/herdr-app/mods/autofixer-panel/main.js`) and `autofixer/control/web/{index.html,app.js,style.css}`.
- **Tests:** `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`, `tests/observability/` (verified in Docker via `bash check.sh all` plus `herdr-app check` / live `herdr-app shot`).
