## ADDED Requirements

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
