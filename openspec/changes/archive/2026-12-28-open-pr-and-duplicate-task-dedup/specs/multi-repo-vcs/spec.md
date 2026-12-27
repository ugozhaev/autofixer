## ADDED Requirements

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
