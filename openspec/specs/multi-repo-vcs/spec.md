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
The system SHALL publish validated changes locally via Git plumbing (`commit-tree`, `update-ref`) without `checkout`, `reset`, or default `push`. Multi-repo publication SHALL write prepared SHAs to a durable `"publishing"` receipt, re-verify lease ownership, update `refs/heads/repair/<key>-v<version>` in every affected repo, and mark the receipt `"published"`. Worker startup and supervisor sweeps SHALL automatically recover any `"publishing"` receipt whose lease is free before claiming new work.

#### Scenario: Partial publication failure recovers cleanly on resume
- **WHEN** the process crashes after updating `repair/proj-42-v3` in repository `api` but before updating `repair/proj-42-v3` in repository `web`
- **THEN** on restart, recovery reads the durable receipt, verifies the already-published commit in `api` and the prepared commit in `web` against their recorded hashes and ownership, finishes updating `web`, and marks the receipt `status = "published"` (or quarantines the task with the exact per-repo state if ownership or base changed)

#### Scenario: Completed publication finalizes receipt status
- **WHEN** two-phase local branch publication updates all affected repositories without error
- **THEN** the project receipt is updated to `status = "published"` so subsequent startup scans do not treat it as an interrupted publication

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
Hosting providers SHALL execute PR status inspection (`get_pr_status`) and sequential `merge_pr` via one shared merge service supporting both operator-confirmed Control API merges and opt-in policy-gated autonomous merges (`autonomy.auto_merge` in `"low_risk"|"all"`). Autonomous merge SHALL run only after green offline `verify`, confirmed independent `review`, conflict-free `git merge-tree`, and path/risk policy checks.

#### Scenario: Auto-merge mode "all" merges verified and reviewed PR automatically
- **WHEN** a profile sets `autonomy.auto_merge = "all"` and a run passes offline verification, independent review, and conflict-free publication with no files matching `require_human_merge_paths`
- **THEN** the engine executes the shared sequential merge chain in `merge_order`, marks the run `merged`, closes the tracker task to `tracker.done`, unblocks dependent tasks, triggers opt-in runtime deploy if applicable, and notifies the operator.

#### Scenario: Auto-merge mode "off" never merges autonomously
- **WHEN** a profile keeps default `autonomy.auto_merge = "off"`
- **THEN** published PRs remain in `published` state awaiting explicit two-step operator merge confirmation.

#### Scenario: Sensitive path match falls back to manual human merge
- **WHEN** a profile sets `autonomy.auto_merge = "all"` with `require_human_merge_paths = ["**/migrations/**"]` and a verified PR edits a migration file
- **THEN** autonomous merge is skipped, the run stays `published`, and the operator is notified that manual merge is required with the matched path reason.

#### Scenario: Multi-repo merge runs strictly in configured merge order
- **WHEN** merging a published multi-repo run (manually or autonomously) whose profile specifies `merge_order = ["web", "mcp"]`
- **THEN** the system verifies all PRs are conflict-free and mergeable before merging any repository, merges `web` first and `mcp` second, and stops immediately without merging remaining repositories if an earlier merge fails.

#### Scenario: Already-merged repository PR is skipped idempotently
- **WHEN** one repository PR in a multi-repo run is already merged while another remains open and mergeable
- **THEN** the merge chain treats the already-merged repository as satisfied, merges only the remaining open PR(s), and marks the overall run `merged` once all PRs are merged.

### Requirement: Read-only open Pull/Merge Request discovery and changed-file inspection
Hosting providers (Bitbucket, Forgejo/Gitea, GitHub) SHALL provide read-only operations to list currently open Pull/Merge Requests (`list_open_prs`) and fetch changed file paths for a specific Pull/Merge Request (`list_pr_files`). Cross-repository open PR discovery SHALL redact untrusted PR text, exclude the current ticket's own `repair/<key>-*` branches, and fail open on transient hosting API errors so unrelated runs are not blocked.

#### Scenario: Open external PRs are listed and redacted across project repositories
- **WHEN** a project has repositories with configured delivery hosts and one repository has open external PRs from other developers alongside the current task's own `repair/<key>-*` PR
- **THEN** open PR discovery returns redacted metadata (`repo_alias`, `number`, `title`, `source_branch`, `target_branch`, `author`, `updated_at`, `url`, bounded `description`) for external open PRs only, excluding branches matching `repair/<current-task-key>-*`.

#### Scenario: Hosting API outage degrades safely during open PR discovery
- **WHEN** a hosting API returns a network or HTTP error while listing open PRs or fetching changed files
- **THEN** discovery logs a redacted warning and returns the remaining available PRs (or an empty list) without aborting the workflow run.

#### Scenario: Changed files of an open PR are normalized to repository-relative paths
- **WHEN** `list_pr_files` is called for an open PR on Bitbucket, Forgejo/Gitea, or GitHub
- **THEN** the adapter returns a deduplicated list of repository-relative file paths modified, added, or deleted by that PR.
