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
