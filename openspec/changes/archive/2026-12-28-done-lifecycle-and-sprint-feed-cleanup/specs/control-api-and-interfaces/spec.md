# control-api-and-interfaces Delta Specification

## MODIFIED Requirements

### Requirement: External tracker board-status sync and effective task completion state
The Control API and poller SHALL synchronize live tracker `board_status` and `sprint_id` and compute `effective_status` and `status_group` (`active`, `queued`, `attention`, `problem`, `done`) separately from `last_run_status`, treating `merged`, `already_done`, `obsolete`, `approved`, `skipped_type`, and the project's configured `done` column as terminal `done` states.

#### Scenario: Externally closed task leaves the problem bucket automatically
- **WHEN** a task's last local run status is `failed` and an external agent or developer moves the ticket on the tracker to `DONE`, `closed`, or the project's configured `tracker.done`
- **THEN** the next poll cycle or `POST /api/v1/tasks/proj-a/TASK-1/sync` records the live `board_status`, sets `effective_status` to `closed_externally` and `status_group` to `done`, while preserving `last_run_status: "failed"` for auditability

#### Scenario: Budget-exhausted task moves to queued as soon as limits are raised
- **WHEN** a task's last local run status is `budget_exhausted`, its live `board_status` is the project's `todo` column, and an operator raises the project's daily budget limit above current daily spend
- **THEN** `GET /api/v1/tasks` immediately reports `effective_status: "queued"` and `status_group: "queued"` (moving it out of `problem`) while keeping `last_run_status: "budget_exhausted"` in task details

#### Scenario: Requeued task in todo column reflects queued state instead of stale failure
- **WHEN** a previously `failed` or `needs_info` task is moved back to the tracker's `todo` column externally or via `note_and_requeue`
- **THEN** after sync `GET /api/v1/tasks` reports `effective_status: "queued"` and `status_group: "queued"` until a worker claims and starts a new run

#### Scenario: Obsolete audit task is grouped under done rather than problem
- **WHEN** a task's latest run status is `obsolete`
- **THEN** `GET /api/v1/tasks` reports `effective_status: "obsolete"` and `status_group: "done"`

## ADDED Requirements

### Requirement: Automatic removal of completed tasks from default feed upon sprint closure
For sprint-enabled boards, default `GET /api/v1/tasks` SHALL hide `done` tasks completed in a closed sprint while keeping all non-`done` tasks visible. The endpoint SHALL return `archived_done_count` and include archived `done` tasks when `include_archived=true` is requested.

#### Scenario: Completed task stays visible during its active sprint and disappears once the sprint closes
- **WHEN** a task finishes in `status_group: "done"` while assigned to sprint `S1` (`status: "active"`)
- **THEN** `GET /api/v1/tasks` includes the task during sprint `S1`; once sprint `S1` transitions to `status: "closed"`, default `GET /api/v1/tasks` excludes it and increments `archived_done_count`, while `GET /api/v1/tasks?include_archived=true` still returns it

#### Scenario: Legacy done task without sprint_id rolls off once a newer sprint starts
- **WHEN** a `done` task on a sprint-enabled board has an empty `sprint_id` and its last update predates the active sprint's `start_day` (or falls on or before a closed sprint's `end_day`)
- **THEN** default `GET /api/v1/tasks` treats it as archived and excludes it while returning it under `include_archived=true`

#### Scenario: Open or problematic task from a closed sprint remains visible
- **WHEN** a task in sprint `S1` has `status_group: "problem"` or `"attention"` and sprint `S1` closes
- **THEN** default `GET /api/v1/tasks` continues to display the task so unfinished work is never silently dropped

#### Scenario: Sprint-less board retains done tasks without sprint-closure hiding
- **WHEN** a project uses a board without sprint support and a task reaches `status_group: "done"`
- **THEN** the task remains accessible in the `done` group of `GET /api/v1/tasks` without being erroneously archived
