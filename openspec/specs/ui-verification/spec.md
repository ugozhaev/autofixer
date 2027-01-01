# ui-verification Specification

## Purpose

TBD - created by archiving change ui-verification-runner. Update Purpose after archive.

## Requirements

### Requirement: Path-gated UI verification eligibility
The system SHALL invoke configured browser UI verification hooks (`autonomy.ui_stage_verify_cmd` and `autonomy.ui_post_merge_cmd`) ONLY when at least one file touched by the patch matches `autonomy.ui_path_patterns`.

#### Scenario: Non-UI backend patch skips browser verification hooks
- **WHEN** a project configures `ui_path_patterns = ["**/view/**", "**/*.js", "**/*.css"]` and a patch modifies only backend worker files (`lib/Worker.php`)
- **THEN** neither `ui_stage_verify_cmd` nor `ui_post_merge_cmd` is executed and the workflow proceeds normally

#### Scenario: UI-touching patch triggers configured browser hooks with enriched context
- **WHEN** a patch modifies a file matching `ui_path_patterns` (for example `web/template/app/js/nav.js`)
- **THEN** the hook receives JSON on stdin including `project_id`, `task_key`, `task_title`, `task_description`, `summary`, `run_id`, `files`, `ui_files`, `unified_diff` (or `diff_text`), and a dedicated `screenshots_dir`

### Requirement: Pre-merge staging UI verification in workflow engine
When `autonomy.ui_stage_verify_cmd` is configured and the patch matches `autonomy.ui_path_patterns`, the workflow engine SHALL run `ui_stage_verify_cmd` before PR publication (after `stage_verify_cmd`, if configured).

#### Scenario: Passing or inapplicable staging UI check allows publication
- **WHEN** `ui_stage_verify_cmd` returns `{"ok": true, "summary": "UI ok"}` or `{"ok": true, "skipped": true, "summary": "staging diverged"}`
- **THEN** the engine emits a `ui_stage_verify` event (`confirmed` or `info`), preserves any returned screenshot paths, and proceeds to PR publication and safe auto-merge

#### Scenario: Real staging UI failure feeds back into fix loop before merge
- **WHEN** `ui_stage_verify_cmd` returns `{"ok": false, "summary": "console error on /tool/55"}` with `infra_error=false` and `auth_expired=false`
- **THEN** the engine emits a `ui_stage_verify` `rejected` event, does NOT publish or merge the PR, attaches the failure details to `task_context`, and retries fixing within `max_attempts`

#### Scenario: Staging UI infra outage or expired auth defers without burning attempts
- **WHEN** `ui_stage_verify_cmd` returns `auth_expired=true` or `infra_error=true` (or times out)
- **THEN** the engine emits `ui_stage_verify` `deferred`, preserves workspace and checkpoint, marks the run `deferred_infra` with backoff (and records `outage_alert:ui_auth:<project_id>` on `auth_expired`), keeps `internal_tasks.stage = "ready"`, and does NOT burn code-fix attempts

### Requirement: Post-merge production UI verification in supervisor
When `autonomy.ui_post_merge_cmd` is configured, the supervisor SHALL execute it once after `autonomy.ui_post_merge_delay_min` minutes for each merged run matching `autonomy.ui_path_patterns`, unless pre-merge `ui_stage_verify` already confirmed live without `skipped=true` and `ui_post_merge_always` is false.

#### Scenario: Passing post-merge UI check records confirmation and screenshots
- **WHEN** a merged UI-touching run reaches `ui_post_merge_delay_min` and `ui_post_merge_cmd` returns `{"ok": true, "summary": "page rendered cleanly", "screenshots": ["pass.png"]}`
- **THEN** the supervisor marks `supervisor:ui_post_merge:<run_id>` as `ok`, clears any UI backoff, and emits a confirmed `ui_post_merge` event with validated screenshot filenames

#### Scenario: Soft-mode post-merge UI failure alerts with screenshot and requeues without false revert
- **WHEN** `ui_post_merge_hard_gate = false` (default) and `ui_post_merge_cmd` returns `{"ok": false, "summary": "TypeError in nav.js", "screenshots": ["fail.png"]}` with `infra_error=false` and `auth_expired=false`
- **THEN** the supervisor emits a rejected `ui_post_merge` event, sends an operator alert (attaching the screenshot image when supported by the notifier), records failure details in `task_context`, requeues the task once for rework, and does NOT set `auto_merge_paused:<project_id>` or open a revert PR

#### Scenario: Hard-mode post-merge UI failure trips circuit breaker and opens revert PR
- **WHEN** `ui_post_merge_hard_gate = true` and `ui_post_merge_cmd` returns a genuine UI regression (`ok=false, infra_error=false, auth_expired=false`)
- **THEN** the supervisor sets `auto_merge_paused:<project_id>`, initiates `create_revert_pr_chain` (when `auto_revert_on_post_merge_failure=true`), requeues the task once for rework, and alerts the operator

#### Scenario: Expired browser auth or infra error during post-merge UI check never triggers revert or pause
- **WHEN** `ui_post_merge_cmd` returns `auth_expired=true`, `infra_error=true`, or times out
- **THEN** the supervisor does NOT set `auto_merge_paused:<project_id>`, does NOT create a revert PR, does NOT requeue the merged task, emits `ui_post_merge` `deferred`, sets exponential backoff (`ui_post_merge_backoff:<run_id>`, expiring after 24h as `skipped_outage`), and on `auth_expired=true` sends a deduplicated operator alert asking to refresh UI session credentials

### Requirement: Safe bounded UI screenshot artifact storage
The system SHALL restrict screenshot paths accepted from external UI hooks to regular image files (`.png`, `.jpg`, `.jpeg`, `.webp`) strictly inside the run's dedicated `screenshots_dir` (rejecting symlinks and path traversal), and SHALL prune old screenshot directories during supervisor cleanup.

#### Scenario: Path traversal or symlink screenshot is rejected
- **WHEN** an external UI hook returns `"screenshots": ["../../etc/passwd", "/tmp/outside.png"]`
- **THEN** the system discards every invalid or out-of-directory path and records only verified filenames strictly inside the run's `screenshots_dir`
