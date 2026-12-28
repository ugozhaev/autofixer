# trackers-and-intake Delta Specification

## ADDED Requirements

### Requirement: Accurate closed-state detection and closure transitions across issue trackers
Issue-state tracker adapters (including GitHub Issues and Forgejo/Gitea Issues) SHALL report a closed issue (`state == "closed"`) with terminal status `"closed"` regardless of lingering workflow labels. Transitioning a task to the configured terminal `done` state (or `"closed"` / `"done"`) SHALL close the issue on the remote tracker and strip active workflow status labels.

#### Scenario: Closed GitHub or Forgejo issue with stale workflow label is recognized as closed
- **WHEN** a GitHub or Forgejo issue has `state = "closed"` and still carries label `needs-rework` or `in-progress`
- **THEN** reading the task via the tracker adapter returns `status = "closed"` rather than the stale label

#### Scenario: Transitioning to done closes the issue and removes active workflow labels
- **WHEN** a workflow or merge hook transitions a GitHub or Forgejo issue to its configured `done` state
- **THEN** the adapter updates the issue to `state = "closed"` and removes workflow status labels (`todo`, `progress`, `review`, `rework`, `approval`)

### Requirement: Automatic board transition to done on terminal outcomes and PR merges
The system SHALL transition tasks to the project's configured `done` column/state (using the durable outbound outbox for outage resilience) whenever:
1. A workflow terminates with `already_done` or `obsolete` audit status,
2. An operator merges the task's PR(s) via the Control API / messenger merge hook, or
3. The supervisor detects that all published PRs for the task's latest run have been merged externally.

#### Scenario: Already-done or obsolete audit closes the board card instead of moving to rework
- **WHEN** a task completes with audit verdict `already_done` or `obsolete`
- **THEN** the system posts the sanitized rationale comment and transitions the board card to `tracker.done` (not `tracker.rework`), queuing the transition in the durable outbox if the tracker is temporarily unreachable

#### Scenario: Operator PR merge moves the ticket to done and syncs local board status
- **WHEN** an authorized operator confirms PR merge for a published task
- **THEN** the merge post-hook posts the merge summary, transitions the ticket to `tracker.done` via the outbox, and updates local `board_status` immediately

#### Scenario: Externally merged PR detected by supervisor transitions ticket without inverting terminal history
- **WHEN** a task's latest run is `published` and the supervisor confirms all its PRs are already merged in git
- **THEN** the supervisor marks that run `merged`, transitions the board ticket to `tracker.done` via the outbox, and emits `pr_merged` once

#### Scenario: Supervisor does not emit a late merge event over an already terminal task
- **WHEN** a task's latest run is already terminal (`already_done`, `obsolete`, or `merged`) and an older attempt had status `published`
- **THEN** the supervisor does NOT overwrite the older attempt with a newer `merged` timestamp or emit a late `pr_merged` event after the terminal run; it only reconciles the board transition to `tracker.done` if the card is still open on the board

### Requirement: Sprint metadata synchronization for sprint-capable trackers
For trackers supporting sprints, the poller SHALL periodically (throttled across processes) fetch active and closed sprint metadata and persist sprint states (`active`, `planned`, `closed`, `start_day`, `end_day`) along with each tracked task's `sprint_id` in local state without exceeding tracker rate budgets.

#### Scenario: Sprint closure is detected and recorded in local state
- **WHEN** a previously active sprint transitions to `closed` on a sprint-capable board
- **THEN** the throttled sprint sync records the sprint's `closed` status in SQLite alongside tasks' `sprint_id` values so downstream consumers can identify tasks completed in closed sprints
