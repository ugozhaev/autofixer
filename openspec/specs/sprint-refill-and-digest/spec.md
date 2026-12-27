# sprint-refill-and-digest Specification

## Purpose

TBD - created by archiving change sprint-management. Update Purpose after archive.

## Requirements

### Requirement: Capacity-Bounded Sprint Refill from Backlog
When `sprint.refill_enabled = true` and an active sprint exists, the platform SHALL move eligible backlog tasks into `sprintId = "active"` until the active sprint reaches `min_active_tasks`, never exceeding `max_active_tasks` and skipping task types in `backlog.skip_task_types`.

#### Scenario: Refill adds only the deficit up to min_active_tasks
- **WHEN** an active sprint currently holds 2 pending tasks, `min_active_tasks = 5`, `max_active_tasks = 8`, and the backlog contains 10 eligible tasks
- **THEN** `refill_active_sprint` SHALL move exactly 3 prioritized tasks (fresh-first, excluding `Epic`) into the active sprint using idempotent `update_task` calls

#### Scenario: Refill is a no-op when sprint already meets capacity or is paused
- **WHEN** the active sprint already has at least `min_active_tasks` open tasks or the project is paused
- **THEN** `refill_active_sprint` SHALL move zero tasks

### Requirement: Sprint Status Summary and Stalled Card Detection
The platform SHALL provide `build_sprint_summary` exposed via `ControlService.get_sprint_status`, CLI `autofixer sprint status`, and Telegram `/sprint [project_id]` reporting active sprint dates/counts, stalled cards exceeding `stalled_hours`, and current project budget spend.

#### Scenario: Operator queries sprint status via Telegram or CLI
- **WHEN** an authorized operator invokes `/sprint` in Telegram or `autofixer sprint status`
- **THEN** the platform SHALL return active sprint name, end date, task counts by stage, any stalled approval/review tasks, and project spend without mutating the board

#### Scenario: Sprintless tracker returns clean unsupported status
- **WHEN** sprint status or refill is requested for a tracker without sprint support (such as `GitHub Issues`)
- **THEN** the service SHALL return `supported = false` cleanly without raising an unhandled error
