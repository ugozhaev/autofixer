# Design

## Context

See `proposal.md` for motivation and scope. Live inspection of the SQLite state store and Control API showed:
- 51 stored runs represented 21 unique tasks, with retries on a single ticket occupying the entire recent-runs list.
- `runs` currently lacks `task_title` and `ticket_url`, leaving UIs with only `project_id/task_key`.
- `StateStore` already stores `budget_usage(day, project_id, tokens, cost_usd)` and `events(stage='board_poll', details_json)` and `ControlService` already implements `get_sprint_status` / `refill_sprint`, so enriching the Control API requires zero new external dependencies or background daemons.
- Both interfaces must preserve all existing security invariants (no profile editing, strict `read` vs `control` scopes, `Idempotency-Key` on mutations, two-step confirmed PR merge, sanitized outputs only, zero internal domain references).

## Goals / Non-Goals

**Goals:**
- Single backend aggregation contract (`GET /api/v1/tasks`, `GET /api/v1/tasks/{project_id}/{task_key}`, enriched `GET /api/v1/projects`, `GET /api/v1/projects/{project_id}`, `GET /api/v1/sprints`, `POST /api/v1/sprints/refill`) shared cleanly by both Web UI and Herdr desktop mod.
- Strict separation of concerns between Tab 1 (**Tasks**: status summary, project/type/search filters, sorting, grouped task feed, task detail) and Tab 2 (**Projects**: project health, daily budgets, repositories, sprints, last poll, per-project pause/resume).
- Zero-downtime SQLite schema upgrade (`ALTER TABLE` additive columns) and backward compatibility for existing `/api/v1/status`, `/api/v1/runs`, `/api/v1/approvals`, CLI, Telegram, and MCP callers.
- Clean visual fit in narrow Herdr side panes (360–460 px) and responsive master-detail split in Web UI.

**Non-Goals:**
- Mirroring unstarted board tickets from external trackers on every UI load (would couple UI latency to external tracker APIs).
- Introducing frontend build toolchains (npm/webpack/React) — both Web UI (vanilla HTML/CSS/JS) and Herdr mod (`gpui-kit` JS) stay zero-build.
- Changing Telegram bot commands or MCP tool schemas.

## Decisions

### 1. Data & Storage Schema (`autofixer/observability/store.py`)
- **Choice:** Add two nullable-default columns to `runs`:
  - `task_title TEXT NOT NULL DEFAULT ''`
  - `ticket_url TEXT NOT NULL DEFAULT ''`
  Auto-migrated in `StateStore.__init__` via `PRAGMA table_info(runs)` + `ALTER TABLE` (same pattern already used for `is_backlog`).
- **Sanitization rule:** `upsert_run` runs `redact_text(task_title)[:300]` and strips `ticket_url` unless it starts with `http://` or `https://`. In `autofixer/workflows/engine.py`, the initial `running` `upsert_run` passes `task_title=""` before `contains_secrets(task.title)` runs, and updates `task_title=task.title, ticket_url=task.url` only after secret rejection passes.
- **Fallback for historical runs:** When a historical run has `task_title == ''`, the task aggregator extracts a best-effort title from (a) an attached approval's `payload.task_title` or (b) a leading `Задача: ...` line in `run.summary`, falling back to `""` cleanly.
- **Alternative considered:** Separate `tasks` table. Rejected because `runs` already keys `(project_id, task_key, task_version)` and an aggregated query over `runs` + `approvals` + latest `events` avoids dual-write drift while staying instant on hundreds/thousands of rows.

### 2. Status Buckets & Default Sorting (`autofixer/control/service.py`)
- **Choice:** Keep raw `status` intact on every task/run, and compute a canonical `status_group` in one place on the backend:
  - `active`: `running`
  - `attention`: `awaiting_approval`, `published`, or any task with a `pending` row in `approvals`
  - `problem`: `failed`, `rejected`, `needs_info`, `budget_exhausted`, `paused`
  - `done`: `merged`, `already_done`, `approved` (when no pending approval)
- **Sort orders (`sort` query parameter):**
  - `attention` (default): pending approval first → `running` → `published` → other statuses, tie-broken by `updated_at DESC`.
  - `updated`: `updated_at DESC`.
  - `cost`: `total_cost_usd DESC`, tie-broken by `updated_at DESC`.
  - `attempts`: `attempts_count DESC`, tie-broken by `updated_at DESC`.
- **Rationale:** Putting grouping, `status_counts`, and sorting in `ControlService` ensures Herdr and Web UI show identical counts and ordering without duplicating business rules in JS.

### 3. Module Contracts & HTTP Routes (`autofixer/control/service.py`, `autofixer/control/http.py`)
- `ControlService.list_tasks(auth, *, project_id=None, status_group=None, status=None, work_type=None, query=None, sort="attention", limit=100) -> dict[str, Any]`
  - Returns `{"tasks": [...], "status_counts": {"all": N, "active": N, "attention": N, "problem": N, "done": N}, "raw_status_counts": {...}}`.
  - `status_counts` reflects the active `project_id` / `work_type` / `q` scope before applying `status_group`/`status` filter so switching status chips keeps all bucket counts visible.
  - Each task item contains: `project_id`, `task_key`, `task_title`, `ticket_url`, `latest_run_id`, `task_version`, `work_type`, `complexity`, `status`, `status_group`, `current_stage`, `current_stage_state`, `attempts_count`, `total_cost_usd`, `total_tokens`, `latest_cost_usd`, `branch`, `pr_urls`, `human_summary`, `updated_at`, `pending_approval` (compact object or `null`).
- `ControlService.get_task_detail(auth, project_id, task_key) -> dict[str, Any]`
  - Returns aggregated task summary, `latest_run` (with `events` timeline), `attempts` (all runs for `(project_id, task_key)` ordered newest-first without `diff_text`), `pending_approval` (full `approval_id`, `kind`, `human_summary`, `created_at`), and `quarantined` boolean (from `receipt_stores.get(project_id)` if available).
- `ControlService.list_projects(auth)` / `ControlService.get_project_detail(auth, project_id)`
  - Enriches existing project dict backward-compatibly with `usage: {"daily_cost_usd", "daily_tokens", "active_runs"}`, `last_poll: {"occurred_at", "pending", "keys"} | null`, and `sprint` (from `sprint_handler("status", project_id, True)` when available on detail or cached/on-demand in `GET /api/v1/sprints`).
- HTTP endpoints added to `ControlHttpServer` and `build_openapi_spec()`:
  - `GET /api/v1/tasks` (`read`)
  - `GET /api/v1/tasks/{project_id}/{task_key}` (`read`)
  - `GET /api/v1/projects/{project_id}` (`read`)
  - `GET /api/v1/sprints` (`read`, optional `?project_id=...`)
  - `POST /api/v1/sprints/refill` (`control`, `Idempotency-Key`, body `{"project_id": "...", "dry_run": false}`)

### 4. Dual-Client UI Architecture
- **Herdr Desktop Mod (`clients/herdr-mod/main.js`, deployed to `~/.config/herdr-app/mods/autofixer-panel/main.js`):**
  - Narrow-first single-column layout (`min_w(0)`, `truncate()`, `whitespace_normal()`, `overflow_y_scrollbar().mode("hover")`).
  - State machine:
    - `activeTab`: `"tasks"` | `"projects"`
    - `selectedTask`: `{ project_id, task_key, selectedRunId, showDiff }` | `null`
    - `selectedProject`: `project_id` | `null`
    - `filters`: `{ statusGroup: "all", projectId: "", sort: "attention" }`
  - In **Tasks** tab: when `selectedTask` is null → status-summary chip bar + project filter chip bar + sort bar + grouped task cards. Clicking a card loads `GET /api/v1/tasks/{project_id}/{task_key}` and opens the inline detail view (`← Назад`, contextual Approve/Reject, clickable/copyable PR links, two-step Merge PRs, quarantine release, stage timeline, attempt history switcher, on-demand Diff viewer via `GET /api/v1/runs/{run_id}/diff`).
  - In **Projects** tab: project-only cards (no task list) with active/paused dot, daily spend progress (`$used / $limit`), repo count, and quick `Pause`/`Resume`. Clicking a card loads `GET /api/v1/projects/{project_id}` and opens the inline project detail view (`← Назад`, budgets/tokens, repos with `base` + `delivery`, sprint status + `Refill`, last `board_poll` timestamp and pending queue).
  - Auto-refresh loop (10s) preserves `activeTab`, filters, and open detail view (re-fetching the open task/project detail smoothly without discarding `_mergeState`).
- **Built-in Web UI (`autofixer/control/web/{index.html,app.js,style.css}`):**
  - Top bar: brand, global status pill, global daily cost/limit + slots, `Poll`, `Pause`/`Resume`, Quick Intake button (collapsible/modal drawer), Bearer token connect control, and tab switcher (`Задачи` | `Проекты`).
  - **Tasks** tab: top status-summary chips, filter bar (project dropdown/chips, work-type dropdown, text search input, sort dropdown), and responsive 2-column master-detail layout (scrollable task feed on left, sticky detail panel on right with inner tabs `Обзор` / `Таймлайн` / `Diff`).
  - **Projects** tab: responsive 2-column master-detail layout (project cards with budget bars and quick Pause/Resume on left; project detail inspector on right with budget meters, repository table, sprint card + Refill action, and last `board_poll` info).
  - SSE stream updates the active tab and currently selected detail panel live without collapsing open confirmations or resetting scroll/selection.

## Risks / Trade-offs

- **Sprint status call latency in `GET /api/v1/projects`:** Calling live external trackers inside `GET /api/v1/projects` could slow down every 10-second Herdr poll. → **Mitigation:** Keep `GET /api/v1/projects` purely local (SQLite + in-memory profiles/budgets + last `board_poll` event, <5 ms); fetch live sprint status only via `GET /api/v1/sprints` when opening the Projects detail view (or clicking refresh sprint), with graceful fallback if a tracker is unreachable.
- **Large SQLite `runs` table over time:** Aggregating across all runs on every poll could grow slower if thousands of runs accumulate. → **Mitigation:** Add an index `idx_runs_project_task_updated ON runs(project_id, task_key, updated_at DESC)` and execute grouping in SQL (`GROUP BY` + latest-row lookup) so queries remain sub-millisecond.
- **URL encoding in `/api/v1/tasks/{project_id}/{task_key}`:** Task keys or project IDs could contain characters needing percent-decoding. → **Mitigation:** Decode path segments with `urllib.parse.unquote` in `ControlHttpServer` and encode on clients with `encodeURIComponent`.
- **Two copies of Herdr mod on local machine:** `clients/herdr-mod/main.js` in repo vs `~/.config/herdr-app/mods/autofixer-panel/main.js` live. → **Mitigation:** Treat `clients/herdr-mod/main.js` as source of truth, sync to `~/.config/herdr-app/mods/autofixer-panel/main.js`, and validate with `herdr-app check` + live `herdr-app shot`.

## Migration Plan

1. SQLite migration is additive and automatic on `StateStore` startup (`ALTER TABLE runs ADD COLUMN task_title/ticket_url`). Existing databases require no manual migration and can roll back cleanly without data loss.
2. Control API additions are strictly additive; existing endpoints keep their response shapes.
3. After Docker verification (`bash check.sh all`), restart the live `autofixer-control` user service so the running HTTP server serves the new endpoints and Web UI, and sync `clients/herdr-mod/main.js` to `~/.config/herdr-app/mods/autofixer-panel/main.js` (Herdr hot-reloads automatically).
