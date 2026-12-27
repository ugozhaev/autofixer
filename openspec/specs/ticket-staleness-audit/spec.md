# ticket-staleness-audit Specification

## Purpose

TBD - created by archiving change ticket-audit-and-sizing. Update Purpose after archive.

## Requirements

### Requirement: Zero-Token Git Evidence Collection
Before invoking any LLM during ticket audit, the platform SHALL inspect each configured project repository via read-only Git plumbing to gather commits since `task.created_at`, commits mentioning `task.key`, and local or remote branches matching `task.key` or `repair/<key>-*`.

#### Scenario: Commits and branches referencing the ticket key are detected
- **WHEN** a repository contains a commit or branch mentioning `PROJ-42` or commits touching tracked paths after `task.created_at`
- **THEN** the Git audit snapshot SHALL include those commit hashes, subjects, changed paths, and matching branch names without making any LLM call or mutating the repository

#### Scenario: No commits exist after task creation
- **WHEN** no commits occurred in any project repository after `task.created_at` and no branches reference the ticket key
- **THEN** the Git audit snapshot SHALL explicitly record zero post-creation commits so the auditor can optimize or skip redundant history inspection

### Requirement: Structured Pre-Flight Staleness Audit Verdict
The platform SHALL run a triage-tier LLM audit grounded in the Git evidence, hydrated ticket comments, and bounded workspace files to classify each audited ticket as `still_valid`, `already_done`, `partially_done`, `obsolete`, `needs_info`, or `needs_approval`.

#### Scenario: Already resolved ticket is not edited
- **WHEN** the auditor returns `already_done` or `obsolete` with supporting evidence
- **THEN** the workflow engine SHALL stop before generating patches, record the audit verdict and evidence in SQLite/journal, and return a non-editing outcome with a comment summary for the board

#### Scenario: Partially resolved ticket narrows execution scope
- **WHEN** the auditor returns `partially_done` with a non-empty `remaining_scope`
- **THEN** the workflow engine SHALL pass the narrowed `remaining_scope` into planning and editing stages instead of re-implementing completed work

#### Scenario: Active developer branch triggers human gating
- **WHEN** Git inspection finds a non-autofixer active branch referencing `task.key`
- **THEN** the auditor SHALL emit `needs_approval` or skip autonomous edits so the platform does not collide with in-flight human work

### Requirement: Ticket Metadata and Comment Hydration
Tracker adapters (`Vibe`, `GitHub Issues`, `Forgejo Issues`, and `InMemoryTracker`) SHALL populate `Task.created_at` and hydrate ticket comments when reading a task for audit or execution.

#### Scenario: Comments override or clarify original description
- **WHEN** a ticket has follow-up comments describing changed requirements or prior resolution
- **THEN** the hydrated `Task.comments` SHALL be redacted and passed to the auditor and stage controller

### Requirement: Read-Only Backlog Audit CLI
The CLI SHALL provide `autofixer audit` to execute pre-flight Git + LLM audits across pending tasks in read-only dry-run mode without claiming tickets, transitioning columns, or modifying repositories.

#### Scenario: Dry-run audit prints structured verdicts without board mutations
- **WHEN** an operator runs `autofixer audit --profile <path> --models <path> --limit 10`
- **THEN** the command SHALL output a JSON summary of verdicts, evidence, and recommended complexity tiers while leaving all board statuses and repositories unchanged

### Requirement: Shared-fix linking and post-merge propagation for duplicate tickets
The platform SHALL reuse `task_dependencies` to track `duplicate_of` links (a sibling ticket covered by a primary Autofixer task) and `covered_by_open_pr` links (a ticket waiting on an unmerged external developer PR), and SHALL propagate PR publication, merge, and decline outcomes automatically without auto-closing tickets to `DONE`.

#### Scenario: Primary PR publication cross-links covered duplicate tickets
- **WHEN** a primary task publishes draft PR(s) with recorded `duplicate_of` sibling tickets
- **THEN** the PR body lists the covered sibling ticket keys and the system posts an idempotent tracker comment on each sibling ticket referencing the primary ticket and clickable PR link(s).

#### Scenario: Merging a primary task notifies and moves duplicate tickets to review
- **WHEN** a primary task transitions to `merged` (via operator-confirmed merge or supervisor merge detection) and has waiting `duplicate_of` dependencies
- **THEN** the system marks those dependencies `unblocked`, posts an idempotent comment on each duplicate ticket with the merged PR link(s), and transitions each duplicate ticket to the project's `review` column (never re-queuing into `todo` and never auto-closing to `DONE`).

#### Scenario: Merging an external open PR moves waiting tickets to review
- **WHEN** the supervisor checks a waiting `covered_by_open_pr` dependency via `get_pr_status` and the external PR is merged
- **THEN** the supervisor marks the dependency `unblocked`, posts an idempotent comment on the waiting ticket with the merged external PR link, and transitions the ticket to the project's `review` column.

#### Scenario: Closing or declining an external open PR without merge re-queues the waiting ticket
- **WHEN** the supervisor checks a waiting `covered_by_open_pr` dependency via `get_pr_status` and the external PR was closed, declined, or superseded without being merged
- **THEN** the supervisor marks the dependency `unblocked`, posts an idempotent comment explaining that the external PR closed unmerged, and returns the waiting ticket to the project's `todo` column so Autofixer can resolve it.
