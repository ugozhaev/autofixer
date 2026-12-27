# Tasks

## 1. Sprint Policy & Tracker Capabilities

- [x] 1.1 Add `SprintPolicy`, `SprintInfo`, and `Task.sprint_id` / `Task.updated_at` to `autofixer/core/models.py`, parse and validate `[sprint]` in `autofixer/core/profiles.py`, and document sanitized example in `examples/profile.single-repo.toml`; verify valid defaults and invalid capacity bounds with unit tests in `tests/core/test_profiles_and_security.py`.
- [x] 1.2 Extend `TrackerCapabilities` (`supports_sprints`), `InMemoryTracker`, and `VibeTracker` (`autofixer/trackers/base.py`, `autofixer/trackers/vibe.py`) with `get_active_sprint`, `list_active_sprint_tasks`, `move_to_active_sprint`, `sprintId = "active"` routing with backlog fallback on `create_task`, and active-sprint-first ordering on `list_pending`; verify with unit tests in `tests/trackers/test_trackers_and_poller.py`.

## 2. Sprint Refill, Stalled Detection & Control/Telegram Integration

- [x] 2.1 Implement `autofixer/workflows/sprints.py` (`refill_active_sprint`, `build_sprint_summary`, stalled approval/review detection, and sprintless-tracker handling) and verify refill bounds, paused no-op, Epic skipping, and stalled detection with unit tests in `tests/workflows/test_sprint_management.py`.
- [x] 2.2 Wire sprint status/refill into `ControlService` (`autofixer/control/service.py`), CLI (`autofixer sprint status|refill` and `_run_poll_cycle` auto-refill in `autofixer/cli.py`), and Telegram `/sprint [project_id]` (`autofixer/messengers/base.py`), verifying CLI/ControlService/Telegram behavior with unit tests in `tests/workflows/test_sprint_management.py`.

## 3. Integration Verification

- [x] 3.1 Run `mypy --ignore-missing-imports autofixer` and full offline Docker verification (`bash check.sh all`), confirming zero type errors, clean repo hygiene, and all tests passing.

## Workflow follow-up

- Archive the change after implementation and live verification when instructed by the user.
