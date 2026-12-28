# Proposal

## Why

Completed, obsolete, and externally closed tasks currently accumulate indefinitely in the task feed and remain stuck in non-terminal columns on issue boards (`IN PROGRESS`, `REWORK`, or legacy labels on closed GitHub/Forgejo issues). Furthermore, the supervisor can resurrect an older `published` attempt and emit a late `pr_merged` event after the task has already reached a terminal `already_done` state, producing inverted timelines and stale clutter.

## What Changes

- **Explicit `done` column in tracker configuration**: Add optional `done` column mapping to `TrackerConfig` (defaulting to `"DONE"` for column-based trackers and `"closed"` for GitHub/Forgejo issue trackers), validated as distinct from active workflow columns.
- **Fix all tracker transitions to `DONE` and closed-state recognition**:
  - `GitHubIssuesTracker` and `ForgejoIssuesTracker`: recognize `issue.state == "closed"` as terminal status `"closed"` in `_to_task()` (overriding stale workflow labels) and PATCH `state = "closed"` when transitioning to `done`/`closed`.
  - `_apply_outcome_to_board()`: transition terminal audit outcomes (`already_done`, `obsolete`) to `profile.tracker.done` instead of `rework` (via the durable outbox).
  - `merge_post_hook()` and `SupervisorEngine` external merge detection: transition merged tasks to `profile.tracker.done` via the durable outbox and immediately sync `board_status` in SQLite.
  - `ControlService.resolve_effective_task_state()`: include `obsolete` in `_DONE_STATUSES` and treat the project's configured `done` column as terminal.
- **Eliminate inverted `merged`-after-`already_done` timelines**:
  - Restrict `SupervisorEngine` post-PR merge/conflict scanning to the latest run per `(project_id, task_key)` so an older `published` attempt never overrides a newer terminal run (`already_done`, `obsolete`, `merged`) with a later `updated_at` / `pr_merged` event.
  - When a task is already terminal locally (`already_done`, `obsolete`, `merged`) but not yet closed on the board, reconcile only the board transition to `done` without rewriting run timestamps or emitting duplicate merge events.
- **Sprint-scoped task feed cleanup**:
  - Persist `sprint_id` on `runs` (additive SQLite migration) and sync active/closed sprint states per sprint-enabled board into a `board_sprints` table during throttled poll syncs.
  - Automatically hide `done` tasks from the default `GET /api/v1/tasks` feed once the sprint in which they were completed has closed (including legacy `done` tasks completed before the current active sprint started). Keep all non-`done` tasks (`active`, `queued`, `attention`, `problem`) visible regardless of sprint closure, and expose an opt-in `include_archived=true` parameter (plus `archived_done_count`) for historical lookup.
- **Out of scope / deferred**:
  - Automatic TTL pruning of `done` tasks on sprint-less boards (tasks on boards without sprints remain in the `done` bucket unless filtered in the UI).
  - Auto-closing `duplicate_of` sibling tasks directly to `DONE` without review (they continue moving to `review` for operator confirmation unless later configured otherwise).

## Capabilities

### New Capabilities

- (none — extends existing tracker, profile, and Control API capabilities)

### Modified Capabilities

- `project-profiles`: Add validated `tracker.done` terminal column mapping to profile configuration and schema.
- `trackers-and-intake`: Require closed-state detection and closure transitions on GitHub/Forgejo issue trackers, board transitions to `done` on terminal outcomes and PR merges, sprint-list sync (`active` + `closed`), and terminal-order protection against late `pr_merged` overrides.
- `control-api-and-interfaces`: Recognize `obsolete` and project-configured `done` columns as terminal `done` states, and hide `done` tasks belonging to closed sprints from the default task feed (with `include_archived=true` opt-in).

## Impact

- **Core models & profiles**: `autofixer/core/models.py`, `autofixer/core/profiles.py`
- **Trackers & storage**: `autofixer/trackers/github_issues.py`, `autofixer/trackers/forgejo_issues.py`, `autofixer/trackers/vibe.py`, `autofixer/trackers/base.py`, `autofixer/observability/store.py`
- **Workflows & CLI**: `autofixer/cli.py`, `autofixer/workflows/supervisor.py`
- **Control API & clients**: `autofixer/control/service.py`, `autofixer/control/http.py`
- **Tests**: `tests/core/test_profiles_and_security.py`, `tests/trackers/test_trackers_and_poller.py`, `tests/workflows/test_supervisor.py`, `tests/workflows/test_audit_and_sizing.py`, `tests/control/test_control_api.py`
