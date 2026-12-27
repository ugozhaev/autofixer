# Design

## Context

See `proposal.md` for motivation. Native Vibe teams support scheduled weekly auto-sprints (`По расписанию`), while Vibe MCP exposes `list_sprints`, `get_sprint`, `create_task(..., sprintId="active")`, and `update_task(..., sprintId="active")`. `autofixer` currently creates Vibe tickets without `sprintId`, has no `[sprint]` profile policy, and has no `/sprint` status or automated refill workflow.

## Goals / Non-Goals

**Goals:**
- Universal, tracker-agnostic sprint policy (`SprintPolicy`) and optional sprint adapter methods (`get_active_sprint`, `move_to_active_sprint`, `list_sprint_tasks`) with graceful no-op/unsupported behavior on sprintless boards.
- Automatic placement of newly created tickets into the active sprint (`sprintId = "active"`) with safe fallback to backlog when no sprint is currently active.
- Capacity-bounded backlog-to-sprint refill (`min_active_tasks`..`max_active_tasks`), stalled approval/review detection, CLI `autofixer sprint status|refill`, and Telegram `/sprint [project_id]`.

**Non-Goals:**
- Browser automation or undocumented HTTP calls to create/close sprints (handled by native Vibe scheduled auto-sprints).
- Live human-team scrum ceremonies or individual developer velocity tracking (scoped to autonomous team sprint operations first).

## Decisions

### 1. Data Models & Profile Extension (`core/models.py`, `core/profiles.py`)
- Add `SprintPolicy` to `ProjectProfile`:
  ```toml
  [sprint]
  use_active_sprint = false
  refill_enabled = false
  min_active_tasks = 5
  max_active_tasks = 10
  stalled_hours = 24
  digest_chat_id = ""
  ```
- Add `sprint_id: str = ""` and `updated_at: str = ""` to `Task` (populated by trackers when available).
- Add immutable `SprintInfo(id, name, status, start_day, end_day, todo_count, in_progress_count, done_count, total_count)`.

### 2. Tracker Sprint Capabilities (`trackers/base.py`, `trackers/vibe.py`)
- Extend `TrackerCapabilities` with `supports_sprints: bool = False` (set `True` on `VibeTracker` and optionally on `InMemoryTracker`).
- Add optional methods on `VibeTracker` and `InMemoryTracker`:
  - `get_active_sprint() -> SprintInfo | None` via `list_sprints(projectKey, teamId, status=["active"])`.
  - `move_to_active_sprint(task: Task, *, idempotency_key: str) -> Task` via `update_task(taskKey, expectedVersion, sprintId="active", idempotencyKey)`.
  - `list_active_sprint_tasks() -> list[Task]` via `list_tasks(projectKey, teamId, sprintId="active", limit=100)`.
- In `VibeTracker.create_task(..., sprint_id: str = "")`: pass `"sprintId": sprint_id` when provided; if `sprint_id == "active"` fails because no sprint is active, retry once without `sprintId` so intake never drops a report.
- In `VibeTracker.list_pending()`: when `use_active_sprint` is enabled on the tracker (passed from `profile.sprint.use_active_sprint`), fetch active-sprint `TO DO` tasks first, then remaining backlog `TO DO` tasks deduplicated by key.

### 3. Sprint Manager (`autofixer/workflows/sprints.py`)
- `refill_active_sprint(profile, adapter, store, budgets, *, dry_run=False)`:
  - Checks `adapter.capabilities.supports_sprints`, `profile.sprint.refill_enabled`, not paused, and `active = adapter.get_active_sprint()` is present.
  - Counts active open tasks (`active.todo_count + active.in_progress_count`); if `>= min_active_tasks` or `>= max_active_tasks`, returns 0 moved.
  - Computes `need = min(min_active_tasks - open_count, max_active_tasks - open_count)`.
  - Selects candidate backlog `TO DO` tasks (`sprint_id == ""`), filters out `skip_task_types`, orders fresh-first (`order_tasks_fresh_first`), and moves up to `need` tasks via `move_to_active_sprint` (skipped when `dry_run=True`).
- `build_sprint_summary(profile, adapter, store, *, now=None)`:
  - Reads `get_active_sprint()` and `list_active_sprint_tasks()`, computes counts per column, identifies cards in `approval` or `review` whose `updated_at` is older than `stalled_hours`, and attaches today's project spend from `StateStore`.

### 4. ControlService, CLI & Telegram Integration
- Add `sprint_handler` on `ControlService` with `get_sprint_status(auth, project_id="")` and `refill_sprint(auth, project_id="", dry_run=False)`.
- Add `autofixer sprint status [--project <id>]` and `autofixer sprint refill [--project <id>] [--apply]` CLI commands, plus run `refill_active_sprint` automatically inside `_run_poll_cycle(..., apply=True)` for enabled non-paused profiles.
- Add `/sprint [project_id]` admin command in `MessengerGateway` formatting a concise Telegram summary.

## Risks / Trade-offs

- **[No active sprint during a gap between scheduled sprints]** → `create_task` falls back to backlog without losing reports, and `refill_active_sprint` cleanly no-ops until the next scheduled sprint becomes active.
- **[Shared board with multiple profiles in one team]** → Refill deduplicates by `board_id` so one team's sprint is refilled once per cycle instead of N times.
