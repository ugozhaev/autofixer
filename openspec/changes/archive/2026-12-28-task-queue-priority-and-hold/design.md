# Design: Per-Task Queue Priority Reordering and Execution Hold

## Context

See `proposal.md` for motivation. Currently:
- `_run_poll_cycle` in `autofixer/cli.py` fetches `pending = poller.poll_once()`, orders each board's tasks via `order_tasks_fresh_first(tasks, stale_days)`, runs `TaskClassifier` on shared boards, checks `budgets.is_paused(profile.id)` / `skip_task_types` / `backlog` / `quarantine`, and claims the first eligible task.
- `ControlService.list_tasks()` only reads the `runs` table, so pending `TO DO` tickets that have not executed yet are invisible in the Tasks feed.

## Goals / Non-Goals

**Goals:**
- Give operators per-task control to move any queued task up/down/top/bottom in execution order or exclude (`hold`) it from autonomous execution.
- Make pending `TO DO` tasks with zero prior runs visible in the `Очередь` (`queued`) view with their real upcoming execution order (`#1`, `#2`, ...).
- Enforce `held` BEFORE `TaskClassifier.classify(...)` on shared boards so held tickets consume zero tokens.

**Non-Goals:**
- Changing remote tracker column order or mutating Vibe/GitHub labels when reordering/holding locally.
- Killing an already running Docker container mid-attempt when `hold` is enabled (the active attempt finishes; subsequent claims are blocked).

## Decisions

### 1. Storage Schema (`autofixer/observability/store.py`)
Add two tables in `SCHEMA_SQL` (additive, zero migration risk):
```sql
CREATE TABLE IF NOT EXISTS task_queue_controls (
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    held INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (board_id, task_key)
);

CREATE TABLE IF NOT EXISTS board_queue_items (
    board_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    ticket_url TEXT NOT NULL DEFAULT '',
    task_type TEXT NOT NULL DEFAULT '',
    sprint_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    board_position INTEGER NOT NULL DEFAULT 0,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (board_id, task_key)
);
CREATE INDEX IF NOT EXISTS idx_board_queue_board ON board_queue_items(board_id, board_position);
```
- **Why key `task_queue_controls` by `(board_id, task_key)` instead of `(project_id, task_key)`?**
  - On shared boards (`shared_board = true`, where two projects share `th-vibe-thp`), the worker inspects pending board tasks BEFORE `TaskClassifier` decides which `project_id` owns a ticket. Keying by `(board_id, task_key)` guarantees `held` and `priority` work deterministically before classification and without duplicating controls across shared-board projects.
  - `ControlService` resolves `board_id = self.profiles[project_id].tracker.board_id` (falling back to latest run's `board_id`).
- **Pending queue snapshot (`replace_board_queue_items(board_id, items)`):**
  - Updated atomically on every poll cycle for each successfully polled `board_id` (stale items removed once they leave `TO DO`).
  - Ticket titles and URLs pass through the existing `_sanitize_title` and `_sanitize_ticket_url` guards (never storing secrets or unsafe schemes).

### 2. Worker Queue Ordering (`autofixer/core/budgets.py`, `autofixer/cli.py`)
- Add pure function:
  ```python
  def order_tasks_with_queue_controls(
      tasks: list[Task],
      stale_after_days: int,
      controls: dict[str, dict[str, Any]],
      *,
      now: datetime | None = None,
  ) -> list[Task]:
  ```
  - Excludes every task where `controls.get(task.key, {}).get("held")` is truthy.
  - Preserves fresh-first ordering within each priority level: computes base rank from `order_tasks_fresh_first(eligible, stale_after_days, now=now)` and sorts stably by `(-int(priority), base_rank)`.
- `_run_poll_cycle` loads `controls = store.get_queue_controls_for_board(bid)` and uses `order_tasks_with_queue_controls(tasks, stale_days, controls)`.

### 3. Control API & Relative Actions (`autofixer/control/service.py`, `http.py`, `mcp.py`)
- **Feed merging & queue positions (`list_tasks`, `get_task_detail`):**
  - Merge `board_queue_items` for each configured project's `board_id` into `grouped` when `(project_id, task_key)` is not already in `runs` (on a shared board, attach unrun items to the primary/first profile for that `board_id` only if not already claimed by another profile's run, preventing duplicate cards).
  - Compute per-board `queue_position` (`1..N`) over all runnable (`not held`) items currently in `board_queue_items` ordered by `(-priority, is_stale, board_position)`.
  - In `resolve_effective_task_state`: if `held` is true and task is neither actively `running` nor `done` → return `("held", "queued")`.
  - Include `queue_priority`, `queue_position`, `held`, `hold_reason` on every task item in `list_tasks` and `get_task_detail` (allowing `get_task_detail` to work cleanly even when `attempts_count == 0`!).
- **Mutation endpoint (`POST /api/v1/tasks/{project_id}/{task_key}/queue`, `control` scope, `Idempotency-Key`):**
  - Relative actions compute exact priority from the board's current runnable queue:
    - `"top"`: `max(priorities, default=0) + 10` (clamped to `1000`, at least `10`)
    - `"bottom"`: `min(priorities, default=0) - 10` (clamped to `-1000`, at most `-10`)
    - `"up"` / `"down"`: step past immediate neighbor in the current board queue order (normalizing equal-priority neighbors cleanly when needed so a single click visibly moves the task by one slot!)
    - `"reset"`: `priority = 0`
    - `"hold"`: `held = True` (optional `reason`, secret-checked + PII-redacted)
    - `"unhold"`: `held = False`, clears `reason`
  - Also accepts explicit `priority` (`-1000..1000`) and `held: bool`.
  - MCP tool: `autofixer_set_task_queue`.

### 4. UI Controls (Herdr Mod & Web UI)
- **Status badge:** `"held"` → `"не брать"` (muted/amber pill, kept under `Очередь`).
- **Task card (queued/held):** show `#1` queue position pill (or `не брать` badge if held), priority indicator when `queue_priority != 0` (`▲` / `▼`), and compact quick buttons on queued cards (`↑`, `↓`, `⏸`/`▶`) with tooltips.
- **Task detail:** dedicated **«Очередь»** control strip with clear tooltips:
  - **«В начало ⤒»** (`top`), **«↑ Выше»** (`up`), **«↓ Ниже»** (`down`), **«В конец ⤓»** (`bottom`), **«Сброс»** (`reset`, shown when `queue_priority != 0`), and **«Не брать в работу»** (`hold`) / **«Вернуть в очередь»** (`unhold`).

## Risks / Trade-offs

- **Shared board attribution for unrun tasks** (a board shared by 2 profiles doesn't know the final project until `TaskClassifier` runs) → Attach unrun `board_queue_items` to the first configured profile on that `board_id` (deduped across sibling profiles that already have a run for that key) so each pending ticket appears once in the queue and controls apply board-wide via `board_id`.
- **Up/down stepping when all tasks have default `priority = 0`** → Assign deterministic descending priorities to the task and its immediate neighbor (e.g. target = neighbor + 10, or materialize neighbor priorities on first step) so a single click on `↑` or `↓` ALWAYS swaps positions visibly.
