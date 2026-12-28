# Tasks

## 1. Echelon 1 — Tracker `done` Configuration, Issue Closure Fixes, and Sprint Listing

- [x] 1.1 Add `done: str = "DONE"` to `TrackerConfig` in `autofixer/core/models.py`, parse/validate it in `autofixer/core/profiles.py` (defaulting to `"closed"` for GitHub/Forgejo and `"DONE"` otherwise, rejecting overlaps with active columns), update `profile_json_schema()`, and verify with unit tests in `tests/core/test_profiles_and_security.py`.
- [x] 1.2 Fix `GitHubIssuesTracker` (`autofixer/trackers/github_issues.py`) and `ForgejoIssuesTracker` (`autofixer/trackers/forgejo_issues.py`) so `_to_task()` returns `status = "closed"` whenever `issue["state"] == "closed"` (even with stale workflow labels) and `transition()` PATCHes `state = "closed"` while stripping managed workflow labels when moving to `done`/`closed`; verify with unit tests in `tests/trackers/test_trackers_and_poller.py`.
- [x] 1.3 Add `list_sprints(statuses=("active", "closed"), limit=20) -> list[SprintInfo]` to `VibeTracker` (`autofixer/trackers/vibe.py`) and `InMemoryTracker` (`autofixer/trackers/base.py`), and verify with unit tests in `tests/trackers/test_trackers_and_poller.py`.

## 2. Echelon 2 — SQLite Sprint Persistence, Board `DONE` Transitions, and Supervisor Timeline Fix

- [x] 2.1 Add additive `runs.sprint_id` column migration and `board_sprints` table with `upsert_board_sprints()` / `list_board_sprints()` in `autofixer/observability/store.py`, extend `upsert_run()` and `sync_task_board_state()` to persist `sprint_id`, and verify with SQLite migration/persistence tests in `tests/core/test_lease_and_budgets.py`.
- [x] 2.2 Update `_apply_outcome_to_board()` and `merge_post_hook()` in `autofixer/cli.py` to transition `already_done`, `obsolete`, and operator-merged tasks to `profile.tracker.done` via `safe_transition` (updating `board_status` immediately), and persist `sprint_id` + `board_sprints` inside the throttled `_run_poll_cycle()` sync block; verify with unit tests in `tests/workflows/test_audit_and_sizing.py`.
- [x] 2.3 Update `SupervisorEngine.sweep()` in `autofixer/workflows/supervisor.py` so section 2b evaluates only the latest run per `(project_id, task_key)`, never overwrites a newer terminal run (`already_done`/`obsolete`/`merged`) with a late `pr_merged` event from an older `published` attempt, transitions newly detected external merges to `profile.tracker.done` via outbox, and reconciles still-open board cards for terminal runs once without mutating run timestamps; verify with unit tests in `tests/workflows/test_supervisor.py`.

## 3. Echelon 3 — Control API Effective `obsolete` State & Closed-Sprint Feed Cleanup

- [x] 3.1 Add `"obsolete"` to `_DONE_STATUSES` and recognize `prof.tracker.done` as terminal in `ControlService.resolve_effective_task_state()` (`autofixer/control/service.py`), hide `done` tasks from closed sprints in default `list_tasks()` while preserving all non-`done` tasks and exposing `archived_done_count` + `include_archived=true` on `GET /api/v1/tasks` (`autofixer/control/http.py`), and verify with Control API tests in `tests/control/test_control_api.py`.
- [x] 3.2 Run full verification suite in Docker (`bash check.sh all`) and verify all tests and repo hygiene checks pass with zero internal references.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive done-lifecycle-and-sprint-feed-cleanup --yes` once `bash check.sh all` is green and all tasks are checked.
- Restart live `autofixer-control.service` and `autofixer-telegram.service` after deployment and verify closed GitHub issues and completed Vibe tickets transition/sync cleanly.
