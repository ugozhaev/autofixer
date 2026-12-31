# project-profiles Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: External trusted multi-repo project profiles
The system SHALL load project configurations exclusively from operator-controlled paths outside any target repository (for example via `--profile` or `--profiles-dir`). A project profile SHALL support one or more repositories (`1 project = N repositories`, where a single repository is `N = 1`), each identified by a unique repository alias with its own local path or remote URL, accepted base branch, allowed read/edit path patterns, forbidden path patterns, and delivery policy.

#### Scenario: Valid multi-repo profile loads successfully
- **WHEN** the operator loads a profile defining two repository aliases (`api` and `web`), each with a valid base branch, allowed edit globs, budget limits, and verification runner configuration
- **THEN** the system validates the profile against the versioned profile schema and registers the project with both repositories under their respective aliases

#### Scenario: Single-repo profile works as a special case
- **WHEN** the operator loads a profile defining a single repository alias
- **THEN** the system accepts and processes it through the same multi-repo pipeline without special-case branching

#### Scenario: Target repository cannot alter trusted profile rules
- **WHEN** a target repository contains files mimicking profile names, verification overrides, or broader path allowlists
- **THEN** the system ignores all untrusted target-repo overrides and enforces only the operator-supplied profile

### Requirement: Profile schema validation and fail-closed rejection
The system SHALL validate every profile file before polling or executing work, including schema version, unique repository aliases, safe relative path patterns without path traversal (`..`, absolute paths, `.git`), distinct board column mappings when applicable, and valid budget/autonomy settings.

#### Scenario: Unsafe path pattern or symlinked profile is rejected
- **WHEN** a profile contains `..`, an absolute edit path, `.git` in allowed paths, or an unrecognized schema version
- **THEN** the system refuses to start processing for that project and reports a clear validation error without mutating any repository or board

### Requirement: Repository and secret isolation in public codebase
The `autofixer` repository SHALL contain zero internal company URLs, private project profiles, credentials, VPN keys, or project-specific domain logic. All credentials and project-specific plugins SHALL be referenced by external path or environment variable from outside the repository.

#### Scenario: Clean open-source repository check
- **WHEN** the repository is inspected or tested in an isolated container without external operator profiles
- **THEN** all built-in tests pass using synthetic fixtures and no external private endpoints or secrets are referenced

### Requirement: Explicit terminal done column configuration
Project tracker profiles SHALL support an optional `tracker.done` field specifying the terminal column or closed state name used when closing completed, already-done, or obsolete tasks. When omitted, column-based trackers SHALL default to `"DONE"` and issue-state trackers (GitHub Issues, Forgejo Issues) SHALL default to `"closed"`. The configured `done` value SHALL be non-empty when set and distinct from `todo`, `progress`, `review`, `rework`, and `approval`.

#### Scenario: Profile defines explicit done column
- **WHEN** an operator profile configures `tracker.done = "Готово"` alongside distinct `todo`, `progress`, `review`, and `rework` columns
- **THEN** profile validation succeeds and exposes `done = "Готово"` on the loaded tracker configuration

#### Scenario: Profile omits done column and receives safe default
- **WHEN** an operator profile omits `tracker.done`
- **THEN** validation succeeds with `done = "DONE"` for Vibe/memory trackers and `done = "closed"` for GitHub/Forgejo trackers

#### Scenario: Conflicting done column is rejected fail-closed
- **WHEN** a profile sets `tracker.done` to the same value as `tracker.rework` or `tracker.progress`
- **THEN** profile validation fails closed with a clear error before polling or mutating any board

### Requirement: Autonomous merge, ticket sanitization, and simplified model profile settings
Trusted external profiles SHALL support `[autonomy]` fields (`auto_merge` in `"off"|"safe"|"all"`, default `"off"`; `require_human_merge_paths`; `forbidden_topics`; `stage_verify_cmd`; `stage_verify_timeout_s`; `post_merge_check_cmd`; `post_merge_check_delays_min`; `auto_revert_on_post_merge_failure`; `quiet_auto_merge_notifications`; `report_language`) and simplified `[models]` fields inheriting omitted values from `models.toml [defaults]`.

#### Scenario: Safe open-source defaults require explicit opt-in for auto-merge
- **WHEN** a profile omits `autonomy.auto_merge`
- **THEN** it defaults to `"off"` and never auto-merges PRs

#### Scenario: Invalid auto_merge mode or unsafe path glob fails validation
- **WHEN** a profile sets `autonomy.auto_merge = "always"` or includes `..` in `autonomy.require_human_merge_paths`
- **THEN** profile validation fails closed with a descriptive error before polling or executing work

#### Scenario: Safe mode and external verification hooks validate cleanly
- **WHEN** a profile configures `autonomy.auto_merge = "safe"`, `forbidden_topics = ["billing", "payment"]`, `require_human_merge_paths = ["**/tariffs/**", "**/auth/**"]`, `stage_verify_cmd = "/path/to/stage_check.sh"`, and `post_merge_check_cmd = "/path/to/prod_check.sh"`
- **THEN** profile validation succeeds and exposes all parsed autonomy settings with safe defaults for omitted fields

#### Scenario: Non-positive verification timeout or delay fails validation
- **WHEN** a profile sets `stage_verify_timeout_s = 0` or sets `post_merge_check_delays_min = [-5]`
- **THEN** profile validation fails closed with a clear error before polling or executing work
