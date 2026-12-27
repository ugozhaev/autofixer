# active-sprint-routing Specification

## Purpose

TBD - created by archiving change sprint-management. Update Purpose after archive.

## Requirements

### Requirement: External Sprint Policy Configuration
Project profiles SHALL support an optional `[sprint]` table (`use_active_sprint`, `refill_enabled`, `min_active_tasks`, `max_active_tasks`, `stalled_hours`, `digest_chat_id`) validated with safe positive bounds (`min_active_tasks <= max_active_tasks`).

#### Scenario: Invalid sprint capacity bounds fail validation
- **WHEN** a profile specifies `min_active_tasks > max_active_tasks` or non-positive `stalled_hours`
- **THEN** profile loading SHALL raise a `ValueError`

### Requirement: Active Sprint Routing for Intake and Polling
When `sprint.use_active_sprint = true` on a sprint-capable board (`Vibe`), newly created tasks SHALL be placed into `sprintId = "active"` (falling back gracefully to the backlog if no sprint is active) and `list_pending` SHALL prioritize tasks in the active sprint ahead of backlog tasks.

#### Scenario: New intake ticket joins active sprint
- **WHEN** `VibeTracker.create_task` is invoked for a profile with `use_active_sprint = true` while an active sprint exists
- **THEN** the Vibe MCP `create_task` payload SHALL include `sprintId = "active"`

#### Scenario: No active sprint falls back cleanly to backlog
- **WHEN** `VibeTracker.create_task` is invoked with `use_active_sprint = true` and the board has no active sprint
- **THEN** the adapter SHALL fall back to creating the task without `sprintId` rather than losing the intake report

#### Scenario: Active sprint tasks precede backlog tasks during polling
- **WHEN** a board has both active-sprint pending tasks and backlog pending tasks
- **THEN** `list_pending` SHALL return active-sprint tasks first with `sprint_id` populated
