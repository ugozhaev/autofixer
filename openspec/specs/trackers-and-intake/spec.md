# trackers-and-intake Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Tracker-agnostic board adapters and parallel polling
The system SHALL support pluggable issue-board adapters behind a neutral task model (including Vibe, GitHub Issues, and Forgejo/Gitea Issues) and SHALL poll multiple configured boards concurrently in a single instance without blocking one board on another's latency or transient errors.

#### Scenario: Heterogeneous boards polled concurrently
- **WHEN** two projects are configured on different boards (for example, one on Vibe and one on Forgejo Issues) and one board is temporarily unreachable
- **THEN** the reachable board continues polling and processing tasks normally while the unreachable board logs a transient warning and retries with backoff

### Requirement: Internal lease ownership across trackers without optimistic locking
The system SHALL acquire and renew an internal exclusive lease for every claimed task before mutating any board or repository state, and SHALL verify lease ownership before every LLM stage, publication, and final delivery, even when the underlying issue tracker lacks native optimistic locking or idempotency keys.

#### Scenario: Concurrent workers on a board without version locking
- **WHEN** two workers observe the same eligible GitHub or Forgejo issue simultaneously
- **THEN** only the worker that acquires the internal lease proceeds to claim and process the issue, while the second worker skips it without duplicate execution

### Requirement: Unified triage and automatic classification
The system SHALL classify incoming tasks by target project (for shared boards), work type (`bug`, `feature`, `chore`, `research`, `needs_info`, or `manual`), and complexity (`low`, `medium`, `high`). Whenever classification confidence is below threshold, the system SHALL NOT start code edits and SHALL request human confirmation or route to manual review.

#### Scenario: Shared board task is routed to the matching project
- **WHEN** a task arrives on a shared board without an explicit project label and clearly references a service owned by project `billing`
- **THEN** the classifier assigns project `billing`, type `bug`, and complexity `low` above threshold and hands the task to the `billing` workflow

#### Scenario: Ambiguous classification pauses for human confirmation
- **WHEN** a task on a shared board cannot be mapped to a single project with sufficient confidence
- **THEN** the system records the proposed classification, requests confirmation via the Control API / messenger, and does not claim or edit any repository

### Requirement: Log and error monitoring auto-ticket intake
The system SHALL provide a pluggable read-only monitoring layer (`monitors`) that queries project-configured error sources (such as log files, Docker/systemd logs, ClickHouse, Loki, or Sentry), normalizes explicit errors into stable fingerprints, deduplicates active/cooldown issues, sanitizes all secrets and PII, and either creates an issue on the project's board (`auto` mode) or submits a confirmation proposal (`confirm` mode).

#### Scenario: Repeated production exception creates exactly one deduplicated ticket
- **WHEN** a monitored service emits 200 identical `NullPointerException` stack traces within 5 minutes
- **THEN** the monitor computes one normalized fingerprint, strips PII and secrets, creates at most one ticket on the target board (or one confirmation item in `confirm` mode), and suppresses duplicates during the active/cooldown window

#### Scenario: Error storm triggers rate protection
- **WHEN** distinct error fingerprints exceed the project's configured per-window intake limit
- **THEN** the monitor trips storm protection, pauses automatic ticket creation for that project, and emits a high-priority alert to the Control API and configured messengers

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
