# multi-repo-vcs Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Coordinated read-only multi-repo workspace snapshot
Before invoking any model or verification step, the system SHALL verify that every configured repository of the project is clean on its accepted base branch, record the exact base commit SHA for each repository alias, and export only profile-approved files from those base commits into an isolated read-only task workspace under `<repo_alias>/<relative_path>`.

#### Scenario: Snapshot pins base revisions across multiple repositories
- **WHEN** a task starts for a project with repositories `api` and `web`
- **THEN** the system records `bases = {api: <sha1>, web: <sha2>}`, exports only allowed blobs from those commits via detached non-checkout worktrees, and rejects symlinks, non-regular files, or dirty working trees

#### Scenario: Base revision drift aborts run before publication
- **WHEN** the accepted base branch of any repository in the project changes while a task is in progress
- **THEN** the system refuses to publish changes and moves the interrupted task receipt to quarantine for human reconciliation

### Requirement: Cross-repo path addressing and patch validation
All plans, patch sets, and review artifacts SHALL address files using `<repo_alias>/<relative_path>`. Every proposed edit SHALL be validated against the corresponding repository's allowed edit paths, forbidden paths, file size limits, and exact unique context match before being applied to an isolated candidate tree.

#### Scenario: Disallowed file path in one repository is rejected
- **WHEN** a candidate patch attempts to modify a test gate, CI config, or path outside `edit_paths` in repository `web` while modifying an allowed file in `api`
- **THEN** the entire candidate patch is rejected and no commit or branch is created in either repository

### Requirement: Two-phase local branch publication and crash recovery
The system SHALL publish validated changes locally via Git plumbing (`commit-tree`, `update-ref`) without `checkout`, `reset`, or default `push`. Across multiple repositories, publication SHALL run in two phases: first create commits and persist prepared commit/base SHAs to the durable receipt, then re-verify ownership and lease, and finally update `refs/heads/repair/<key>-v<version>` identically in every affected repository.

#### Scenario: Partial publication failure recovers cleanly on resume
- **WHEN** the process crashes after updating `repair/proj-42-v3` in repository `api` but before updating `repair/proj-42-v3` in repository `web`
- **THEN** on restart, recovery reads the durable receipt, verifies the already-published commit in `api` and the prepared commit in `web` against their recorded hashes and ownership, and finishes updating `web` (or quarantines the task with the exact per-repo state if ownership or base changed)

### Requirement: Optional PR/MR delivery and rework loop
When explicitly enabled by a project profile's delivery policy, the system SHALL push the published `repair/*` branch(es) to the configured remote host (Bitbucket, GitHub, or Forgejo/Gitea) and open draft Pull/Merge Requests with cross-links between all affected repositories and optional merge-order hints. The system SHALL NEVER auto-merge PRs/MRs.

#### Scenario: Multi-repo draft PR creation with cross-references
- **WHEN** a multi-repo fix is published for a project whose delivery policy enables draft PRs
- **THEN** the system opens one draft PR per affected repository, links all sibling PR URLs in each description and in the tracker comment, and leaves merging to a human

#### Scenario: Human review feedback triggers rework iteration
- **WHEN** a task with an existing published branch/PR is moved back to the rework state with human review comments
- **THEN** the system starts a new versioned run that includes the sanitized review feedback and produces an updated candidate rather than silently force-pushing unverified commits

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

### Requirement: Operator-triggered PR status check and sequential multi-repo merge
Hosting providers (Bitbucket, Forgejo/Gitea, GitHub) SHALL expose PR status inspection (`get_pr_status`) and explicit PR merge (`merge_pr`) operations for use ONLY by authenticated operator-confirmed Control API requests. Autonomous workflows and supervisors SHALL NEVER invoke `merge_pr`.

#### Scenario: Multi-repo merge runs strictly in configured merge order
- **WHEN** an operator confirms merging a published multi-repo run whose profile specifies `merge_order = ["web", "mcp"]`
- **THEN** the system verifies all PRs are conflict-free and mergeable before merging any repository, merges `web` first and `mcp` second, and stops immediately without merging remaining repositories if an earlier merge fails.

#### Scenario: Already-merged repository PR is skipped idempotently
- **WHEN** one repository PR in a multi-repo run is already merged while another remains open and mergeable
- **THEN** the merge chain treats the already-merged repository as satisfied, merges only the remaining open PR(s), and marks the overall run `merged` once all PRs are merged.
