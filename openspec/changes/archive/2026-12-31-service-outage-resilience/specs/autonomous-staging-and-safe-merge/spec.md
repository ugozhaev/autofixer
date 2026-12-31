# Delta for autonomous-staging-and-safe-merge

## MODIFIED Requirements

### Requirement: External pre-merge staging verification hook
When `autonomy.stage_verify_cmd` is configured in a trusted external profile, the system SHALL execute the command before PR publication passing a JSON payload (`project_id`, `board_id`, `task_key`, `task_title`, `run_id`, `attempt`, `bases`, `files`, `unified_diff`, `workspace_dir`) via stdin with a bounded timeout (`autonomy.stage_verify_timeout_s`), and parse a JSON verdict (`{"ok": bool, "summary": str, "details": str, "infra_error": bool (optional)}`) from stdout.

#### Scenario: Passing staging verification enables safe auto-merge
- **WHEN** `stage_verify_cmd` exits 0 and returns `{"ok": true, "summary": "staging green"}`
- **THEN** the system records a confirmed `stage_verify` event, publishes the branch/PR, and proceeds to `evaluate_auto_merge_eligibility` and autonomous merge (if eligible)

#### Scenario: Failing staging verification blocks merge and surfaces logs
- **WHEN** `stage_verify_cmd` returns `{"ok": false, "summary": "500 on /endpoint"}` or exits non-zero with a permanent code/test failure
- **THEN** the system records a rejected `stage_verify` event with redacted output, does NOT publish or auto-merge the PR, and either triggers a fix retry (within attempt budget) or leaves the task for attention with the staging failure summary

#### Scenario: Infrastructure outage in staging verification defers task without burning code-fix attempts
- **WHEN** `stage_verify_cmd` times out, fails with SSH transport error (exit code 255 / connection refused), or returns `{"ok": false, "infra_error": true, "summary": "staging host unreachable"}`
- **THEN** the system records a `stage_verify` event with state `deferred`, preserves the workspace and `task_context`, marks the run `deferred_infra` with exponential backoff, leaves `internal_tasks.stage = "ready"`, does NOT consume code-fix retries, and retries automatically once the staging host recovers

#### Scenario: Command absence keeps default offline-only pipeline
- **WHEN** `autonomy.stage_verify_cmd` is empty or omitted
- **THEN** the pre-merge staging hook is skipped and existing behavior is preserved

### Requirement: Post-merge production verification, trust metrics, and automatic revert
When `autonomy.post_merge_check_cmd` is configured, the supervisor SHALL execute it at configured delay windows (`autonomy.post_merge_check_delays_min`) after each merged run (deduplicated per `(run_id, window_min)` in SQLite). The supervisor SHALL distinguish genuine production regressions (`ok=False, infra_error=False`) from monitoring infrastructure outages (`infra_error=True`, timeouts, or SSH/network transport errors).

#### Scenario: Clean post-merge check increments project reliability telemetry
- **WHEN** a PR has been merged for at least the configured window and `post_merge_check_cmd` returns `{"ok": true, "summary": "0 errors"}`
- **THEN** the supervisor emits a confirmed `post_merge_check` event, marks that window checked in SQLite so it is not re-run, and exposes clean/total post-merge check counts in Control API statistics

#### Scenario: Post-merge regression trips circuit breaker, alerts operator, and initiates revert
- **WHEN** `post_merge_check_cmd` returns `{"ok": false, "summary": "fatal error in touched file"}` without `infra_error=true` and not caused by transport timeout/SSH failure
- **THEN** the supervisor sets `auto_merge_paused:<project_id>`, marks the window checked (`fail`), emits a rejected `post_merge_check` event, creates a revert PR when `auto_revert_on_post_merge_failure=true` (persisting `pending_revert:<run_id>` for retry if the hosting API is down), requeues the task once for rework with the failure report, and sends a high-priority operator alert

#### Scenario: Infrastructure outage during post-merge check defers check without false revert or circuit breaker
- **WHEN** `post_merge_check_cmd` times out, fails with SSH/network error, or returns `{"ok": false, "infra_error": true, "summary": "prod log host unreachable"}`
- **THEN** the supervisor does NOT set `auto_merge_paused:<project_id>`, does NOT create a revert PR, does NOT requeue the merged task, leaves the `(run_id, window_min)` check flag unset, records a backoff timestamp (`post_merge_backoff:<run_id>:<window_min>`), emits a `post_merge_check` event with state `deferred`, and re-runs the check automatically on subsequent sweeps until the host recovers (up to 24 hours past the window)
