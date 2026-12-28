# Design

## Context

See [proposal.md](proposal.md) for motivation and scope.

Current architecture and observed production SQLite facts (`source -> fact -> decision`):
- **Schema inspection (`autofixer/observability/store.py`):** `runs` stores `updated_at`, `tokens_used`, `cost_usd`, `status`, `work_type`, `complexity`, `board_status`, but has no `started_at`, `finished_at`, or `duration_seconds`. `budget_usage` stores `day`, `project_id`, `run_id`, `tokens`, `cost_usd`, `model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens`, `recorded_at`, but has no `duration_ms`.
- **Live SQLite state measurement (91 runs, 3,532 events, 1,318 `budget_usage` rows, 6 `dialog_sessions`):**
  - *Fact 1:* Naive `MAX(events.occurred_at) - MIN(events.occurred_at)` severely overstates execution duration because post-run events (`pr_merged`, `pr_conflict`, `task_dialog`, `supervisor_stale`, `approval_approved`, `task_unblock`, `runtime_deploy`) are logged hours after execution ends. Furthermore, `dialog_chat` rows in `budget_usage` reuse the task's latest `run_id` hours later.
  - *Decision 1:* Record explicit active wall time (`duration_seconds`) on `runs` inside `BugfixEngine.execute(...)`, and for historical runs (`duration_seconds <= 0`) compute a gap-segmented estimate using only execution-stage events and non-dialog `budget_usage` timestamps, splitting idle gaps `> 1800s` (30 minutes).
  - *Fact 2:* Several failed/stale runs had `runs.cost_usd = 0.0` while `budget_usage` held significant real spend (sum across runs in `runs` was ~$53 vs ~$90 in `budget_usage` for those same `run_id`s).
  - *Decision 2:* Keep `budget_usage` as the single authoritative source of cost/token totals in analytics, AND sync `runs.tokens_used`/`runs.cost_usd` with `store.get_run_usage(run_id)` on `BugfixEngine.execute(...)` exit (and in `store.upsert_run` fallback) so run cards and task summaries match the ledger.
  - *Fact 3:* Interactive `dialog_sessions` stay open for long idle periods (up to ~97 minutes for <$1 spend) compared to autonomous runs (median ~6 minutes).
  - *Decision 3:* Track `dialog_duration_seconds` and `dialog_cost_usd` separately from autonomous run active execution time (`duration_seconds`), so open interactive terminal panes never distort autonomous execution KPIs.
  - *Fact 4:* `budget_usage.stage` was empty (`""`) for standard workflow calls because `ModelRouter.invoke` defaulted `stage=""`.
  - *Decision 4:* Record `duration_ms` in `ModelRouter.invoke` automatically on every call and pass explicit `stage` names from key callers (`triage`, `audit`, `plan`, `plan_review`, `edit`, `review`, `conflict_resolve`, `summary`, `dialog_chat`, `interactive_dialog`), grouping historical empty rows under `(legacy)` in `by_stage`.

## Goals / Non-Goals

**Goals:**
- Additive, zero-downtime SQLite schema migration with full backwards compatibility for existing `state.db` files and existing `GET /api/v1/costs` consumers.
- Accurate active execution time measurement for all new runs and LLM calls, plus honest gap-segmented estimation for historical runs.
- Rich, consistent statistics payload served by `GET /api/v1/stats`, `GET /api/v1/costs`, and MCP `autofixer_stats`.
- Full parity between Web UI (including mobile Telegram Mini App) and Herdr Desktop mod for the renamed **«Статистика»** tab.

**Non-Goals:**
- Rewriting ClickHouse / OTLP / Sentry external sinks (stays out of scope; SQLite remains the self-contained source of truth).
- Changing budget enforcement semantics or cost estimation pricing formulas.
- Introducing external charting libraries or frontend build steps (Web UI remains zero-dependency vanilla JS/CSS; Herdr mod uses native `gpui-kit` primitives).

## Decisions

### 1. SQLite Schema Additions & Backwards-Compatible Migration (`autofixer/observability/store.py`)

Add columns idempotently in `StateStore.__init__` (via `PRAGMA table_info` + `ALTER TABLE`, matching existing migration pattern):
- `runs`:
  - `started_at TEXT NOT NULL DEFAULT ''`
  - `finished_at TEXT NOT NULL DEFAULT ''`
  - `duration_seconds REAL NOT NULL DEFAULT 0.0`
- `budget_usage`:
  - `duration_ms INTEGER NOT NULL DEFAULT 0`

`StateStore.upsert_run(...)` gains optional keyword parameters:
- `started_at: str = ""` (on `INSERT`, defaults to `_now_iso()`; on `ON CONFLICT`, preserves non-empty existing `runs.started_at`).
- `finished_at: str = ""` (on `ON CONFLICT`, updates when non-empty).
- `duration_seconds_delta: float = 0.0` (accumulated via `runs.duration_seconds + MAX(0.0, excluded_delta)`, so resumed runs after human approval sum active segments without double-counting wait time).

`StateStore.add_budget_usage(...)` and `BudgetManager.record_usage(...)` gain optional keyword parameter:
- `duration_ms: int = 0` (clamped to `>= 0`).

### 2. Run & LLM Timing Instrumentation

- **`autofixer/llm/router.py` (`ModelRouter.invoke`):**
  - Capture `t0 = time.monotonic()` immediately before `provider.structured(...)` and compute `duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))` after it returns.
  - Pass `duration_ms=duration_ms` to `self.budgets.record_usage(...)`.
  - Add optional `stage: str = "triage"` parameter on `invoke_triage(...)` so triage calls automatically tag `stage="triage"` instead of empty string.
- **`autofixer/workflows/engine.py` (`BugfixEngine.execute`):**
  - Wrap the body of `execute(...)` with `exec_t0 = time.monotonic()` and a single `finally:` block that computes `elapsed = max(0.0, time.monotonic() - exec_t0)`, fetches `(ledger_tokens, ledger_cost) = self.store.get_run_usage(run_id)`, and calls a lightweight `self.store.finalize_run_metrics(run_id, duration_seconds_delta=elapsed, finished_at=_now_iso(), tokens_used=max(total_tokens, ledger_tokens), cost_usd=max(total_cost, ledger_cost))`.
  - Why `finally:` instead of patching 15+ return branches? Every early return (`rejected`, `skipped_type`, `needs_human`, `awaiting_approval`, `published`, `failed`, `budget_exhausted`, `paused`, unhandled exceptions) is guaranteed to record exact active duration and flush authoritative ledger cost/tokens with zero drift across branches.
  - Pass `stage` hints (`audit`, `plan`, `plan_review`, `edit`, `review`, `conflict_resolve`, `summary`) into `router.invoke(...)` calls in `engine.py`, `stages.py`, `reviewer.py`, `auditor.py`, and `classifier.py` where straightforward.

### 3. Historical Duration Fallback & Active vs. Dialog Time Separation

Defined as a pure helper in `autofixer/observability/store.py`:
- **`_NON_EXEC_EVENT_STAGES`** (excluded when estimating historical run execution duration):
  `{"board_poll", "pr_merged", "pr_conflict", "task_dialog", "project_dialog", "panel_dialog", "approval_approved", "approval_rejected", "task_unblock", "supervisor_unblock", "supervisor_stale", "supervisor_mcp", "supervisor_self_repair", "runtime_deploy", "control_pause", "control_resume", "task_queue_updated", "project_limits_update", "tracker_outbox", "tracker_comment", "tracker_update", "tracker_create", "dialog_session_started", "dialog_session_closed"}`.
- **`_DIALOG_BUDGET_STAGES`**: `{"dialog_chat", "interactive_dialog"}`.
- **Per-run effective duration resolver (`_resolve_run_duration`):**
  1. If `runs.duration_seconds > 0`: return `(float(runs.duration_seconds), False)` (`duration_estimated = False`).
  2. Otherwise collect sorted UTC timestamps from:
     - `events.occurred_at` for that `run_id` where `stage NOT IN _NON_EXEC_EVENT_STAGES`, and
     - `budget_usage.recorded_at` for that `run_id` where `stage NOT IN _DIALOG_BUDGET_STAGES`.
  3. Sum consecutive deltas `dt = (t[i] - t[i-1]).total_seconds()` for `0 < dt <= 1800` (30-minute segment cap so approval/retry gaps are never counted as active work).
  4. If the summed span is `0` and the run has `budget_usage.duration_ms > 0` (non-dialog), fall back to `SUM(duration_ms) / 1000.0`.
  5. Return `(round(seconds, 1), seconds > 0)` (`duration_estimated = True` when derived from timestamps).
- **Interactive dialog session duration:**
  - Computed from `dialog_sessions` rows whose `substr(started_at, 1, 10) >= since_day` (or matching `project_id`), using `(closed_at or last_synced_at) - started_at`, clamped to `>= 0`. Kept in `totals.dialog_duration_seconds` and `totals.dialog_sessions_count` so it is visible without polluting autonomous run timings.

### 4. Unified Statistics Contract (`StateStore.get_statistics`, `ControlService.get_statistics`, HTTP & MCP)

- **Query inputs:** `period: "today" | "7d" | "30d" | "all"` (default `"7d"`), optional `project_id: str | None`.
- **Period filtering:**
  - `budget_usage`: `day >= since_day` (and optional `project_id = ?`).
  - `runs`: `substr(COALESCE(NULLIF(started_at, ''), updated_at), 1, 10) >= since_day` (and optional `project_id = ?`). Also include any `runs` referenced by period `budget_usage` rows so no spend is orphaned.
  - `dialog_sessions`: `substr(started_at, 1, 10) >= since_day` (and optional `project_id = ?`).
- **Response schema (returned by both `GET /api/v1/stats` and `GET /api/v1/costs`):**
  - Top-level: `period`, `since_day`, `project_id`, `totals`, `by_project`, `by_task`, `by_model`, `by_day`, `by_status`, `by_stage`.
  - `totals`:
    - Existing: `cost_usd`, `tokens`, `input_tokens`, `output_tokens`, `calls`, `tasks_count`, `projects_count`
    - Added: `runs_count`, `completed_tasks_count`, `merged_runs_count`, `published_runs_count`, `failed_runs_count`, `success_rate_pct`, `duration_seconds`, `avg_duration_per_run_seconds`, `avg_duration_per_task_seconds`, `median_duration_per_task_seconds`, `llm_duration_seconds`, `avg_cost_per_task_usd`, `avg_cost_per_run_usd`, `avg_cost_per_completed_task_usd`, `dialog_cost_usd`, `dialog_tokens`, `dialog_sessions_count`, `dialog_duration_seconds`, `duration_estimated_runs`.
  - `by_project[]`: existing fields (`project_id`, `cost_usd`, `tokens`, `input_tokens`, `output_tokens`, `calls`, `tasks_count`, `share_pct`, `daily_limit_usd`) + `runs_count`, `completed_tasks_count`, `failed_runs_count`, `success_rate_pct`, `duration_seconds`, `duration_share_pct`, `avg_cost_per_task_usd`, `avg_duration_per_task_seconds`, `dialog_cost_usd`.
  - `by_task[]` (top 50): existing fields (`project_id`, `task_key`, `task_title`, `status`, `cost_usd`, `tokens`, `calls`, `share_pct`) + `work_type`, `complexity`, `attempts_count`, `duration_seconds`, `duration_share_pct`, `avg_duration_per_attempt_seconds`, `llm_duration_seconds`, `dialog_cost_usd`, `dialog_tokens`, `duration_estimated`.
  - `by_model[]`: existing fields (`model`, `provider`, `tier`, `legacy`, `cost_usd`, `tokens`, `input_tokens`, `output_tokens`, `calls`, `share_pct`) + `avg_cost_per_call_usd`, `duration_seconds`, `avg_call_duration_seconds`.
  - `by_day[]` (last 31 days): existing fields (`day`, `cost_usd`, `tokens`, `calls`) + `runs_count`, `tasks_count`, `completed_tasks_count`, `duration_seconds`.
  - `by_status[]`: `status`, `runs_count`, `tasks_count`, `cost_usd`, `duration_seconds`, `share_pct`, `duration_share_pct`.
  - `by_stage[]`: `stage`, `legacy`, `cost_usd`, `tokens`, `calls`, `duration_seconds`, `share_pct`.
- **Outcome definitions:**
  - Completed statuses: `{"merged", "already_done", "obsolete", "closed_externally"}` (plus `runs.board_status` in `TERMINAL_BOARD_STATUSES`).
  - Failed statuses: `{"failed", "error", "timed_out", "budget_exhausted"}`.
  - `success_rate_pct`: computed over terminal tasks (`completed / (completed + non_completed_terminal) * 100`, where active/queued/awaiting_approval/published are excluded from the failure denominator so in-flight tasks don't artificially tank success rate; `0.0` when denominator is `0`).
- **Task feed & detail enrichment (`ControlService.list_tasks` / `get_task_detail`):**
  - Add `total_duration_seconds` (sum across attempts) and `latest_duration_seconds` on task items in `GET /api/v1/tasks`, and `duration_seconds` on each attempt in `GET /api/v1/tasks/{project_id}/{task_key}` so duration is visible inline when inspecting any task.
- **Endpoints & MCP:**
  - `GET /api/v1/stats` (`read` scope) and `GET /api/v1/costs` (`read` scope) both delegate to `service.get_statistics(...)`; OpenAPI 3.1 spec documents both.
  - `autofixer_stats` added to `MCP_TOOLS` in `autofixer/control/mcp.py` (`period`: enum `today|7d|30d|all`, optional `project_id`).

### 5. UI Design: Web UI (Telegram Mini App) & Herdr Mod

- **Tab renaming & deep links:**
  - Tab button text changes from `Расходы` to `Статистика` (retaining `$X.XX` daily spend pill).
  - Support both `?tab=stats` and legacy `?tab=costs` in Web UI deep links.
  - Both clients call `/api/v1/stats` (with identical query params `period` and `project_id`).
- **Duration formatter (`formatDuration(sec)`):**
  - `< 1s` -> `—` (if 0) or `<1с`, `< 60s` -> `42с`, `< 3600s` -> `6м 12с`, `>= 3600s` -> `2ч 15м`.
- **KPI Strip (2x2 compact grid in Web UI; 2x2 / stacked compact card in Herdr):**
  1. **Расход**: `$93.50` | `ср. $2.40/зад. · диалоги $3.68`
  2. **Время работы**: `16ч 50м` | `ср. 25м/зад. · 11м/поп.` (shows `~` indicator if historical estimates are included)
  3. **Задачи**: `39 зад. · 91 прог.` | `готово 8 (24%) · ошибок 50`
  4. **Токены**: `26.6M · 1318 выз.` | `in 21M / out 5.6M`
- **Breakdown controls:**
  - Period chips: `Сегодня` | `7д` | `30д` | `Всё`
  - Project chips: `Все проекты` | `<project_id>...`
  - Dimension chips (5 dimensions in BOTH Web UI and Herdr): `Проекты` | `Задачи` | `Модели` | `Дни` | `Статусы`
  - Metric toggle chips (when dimension supports both cost & time — Projects, Tasks, Days, Statuses): `По расходу ($)` | `По времени (⏱)` — re-sorts rows and scales the share bar accordingly, while ALWAYS displaying both cost and duration in each row!
- **Row presentation:**
  - **Проекты**: `project_id` | `$35.80 · 13ч 55м` — bar — `24 зад. (63 прог.) · ср. $1.49 / 34м на зад. · успех 25% · лим./день $50`
  - **Задачи**: `KEY — title` (clickable to open task detail for real tasks) | `$5.33 · 20м 36с` — bar — `project · статус · 3 поп. · 1.2M tok · диалог $0.50`
  - **Модели**: `model` | `$18.43 · 19.7%` — bar — `provider · tier · 890k tok · 17 выз. · ср. $1.08 / 45с`
  - **Дни**: `YYYY-MM-DD` | `$42.10 · 8ч 12м` — bar — `18 зад. · 41 прог. · готово 4 · 12M tok`
  - **Статусы**: `статус (рус. метка)` | `$16.01 · 36м 36с` — bar — `6 прог. (6 зад.) · доля расхода 17.1%`
- **Task detail view:**
  - Show total active duration in the task detail metrics line (`Время: 12м 30с`) and per-attempt duration (`#1 · published · $2.16 · 15м 06с`) when `duration_seconds > 0`.

## Risks / Trade-offs

- **[Historical duration estimation omits first-stage lead time before the first event/usage timestamp]** → Explicitly track `duration_estimated_runs` and `duration_estimated` flags so operators know historical rows are lower-bound estimates while all new runs have exact wall-clock timing from `BugfixEngine.execute`.
- **[Single SQLite query over `events` + `budget_usage` + `runs` could slow down as DB grows]** → Restrict timestamp fetch to `run_id`s belonging to runs in the selected period that actually have `duration_seconds <= 0` (once new runs populate `duration_seconds`, zero `events` scanning is needed for them), leveraging existing `idx_events_run` and `idx_budget_run` indexes.
- **[Backward compatibility for existing scripts/tests calling `/api/v1/costs` or `get_cost_analytics`]** → Keep `/api/v1/costs` route and `ControlService.get_cost_analytics` / `StateStore.get_cost_analytics` aliases returning the superset schema with all original keys intact.
- **[Herdr narrow sidebar width]** → Keep KPI strip and chips wrappable (`flex_wrap`, `min_w(0)`, `truncate`) and validate via `herdr-app check` and `node --check`.

## Migration Plan

1. Additive `ALTER TABLE` migrations execute automatically in `StateStore.__init__` on startup (`started_at`, `finished_at`, `duration_seconds` on `runs`; `duration_ms` on `budget_usage`). No destructive schema changes; safe to roll back code without breaking SQLite readability.
2. Deploy updated Control API, worker, Web UI, and Herdr mod; existing data immediately populates the Statistics tab using the historical fallback estimator, and all new runs/LLM calls record exact timing.
