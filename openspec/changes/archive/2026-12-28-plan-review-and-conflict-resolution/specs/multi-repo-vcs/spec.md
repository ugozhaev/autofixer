## ADDED Requirements

### Requirement: Non-mutating pre-PR merge-conflict detection
Before publishing and opening draft Pull/Merge Requests against a target branch, the system SHALL refresh the target ref when a remote is configured and check via non-mutating Git merge simulation (`git merge-tree --write-tree`) that every modified repository merges cleanly into the target branch without touching any working tree.

#### Scenario: Clean merge proceeds to draft PR creation
- **WHEN** all modified repositories merge cleanly against the latest target ref in `git merge-tree --write-tree`
- **THEN** publication proceeds normally and draft PRs are opened without mutating local checkouts.

#### Scenario: Target branch conflict blocks broken PR and feeds rework attempt
- **WHEN** `git merge-tree --write-tree` reports a merge conflict against the latest target ref in any modified repository
- **THEN** the system does not open a broken draft PR, records the conflicting repository alias and file paths in attempt history and a `conflict:rejected` journal event, and allows the next attempt (or rework cycle) to rebuild against the updated target branch.

### Requirement: Automated supervisor post-PR conflict detection and return to todo
During periodic supervisor sweeps, the system SHALL check recently published unmerged runs that have open draft PR links against the latest remote target refs via non-mutating `git merge-tree --write-tree` and automatically return conflicted tasks to the tracker `todo` column.

#### Scenario: Newly conflicted open PR is automatically returned to todo once
- **WHEN** an unmerged published run with `pr_urls` conflicts with the latest target ref (`origin/<target_branch>`) and no alert has been sent for that `(run_id, target_sha)` pair
- **THEN** the supervisor posts a sanitized comment on the tracker task listing the conflicting repository aliases and file paths, transitions the card back to the profile's `todo` column for rebuild, emits a `pr_conflict` journal event, and notifies the operator once.

#### Scenario: Already-merged PR branch is skipped without re-opening the task
- **WHEN** a published branch's commit is already an ancestor of the target ref (`git merge-base --is-ancestor`)
- **THEN** the supervisor skips conflict checks for that repository and does not transition the tracker card.
