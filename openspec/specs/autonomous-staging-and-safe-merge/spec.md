# autonomous-staging-and-safe-merge Specification

## Purpose

Provides deterministic risk gating, hard topic exclusion, external pre-merge staging verification, post-merge production monitoring with automatic revert and circuit breaker, and quiet operator notifications so Autofixer can safely auto-merge routine fixes while escalating only high-risk changes and regressions.

## Requirements

### Requirement: Hard exclusion of operator-forbidden domains before editing
The system SHALL reject or defer tasks matching operator-configured forbidden topics (`autonomy.forbidden_topics`) or requiring edits to `repos.<alias>.forbidden_paths` before any patch is applied or published.

#### Scenario: Ticket matching a forbidden topic is excluded before editing
- **WHEN** a project profile configures `autonomy.forbidden_topics = ["billing", "payment"]` and a task's title or description matches a forbidden topic (or triage classifies it into a forbidden domain)
- **THEN** the workflow transitions the task out of active execution (`deferred` / `needs_attention` per policy) with an explicit reason, makes zero repository edits, and opens no PR

#### Scenario: Patch touching forbidden_paths is blocked fail-closed
- **WHEN** an agent produces edits matching `repos.<alias>.forbidden_paths`
- **THEN** patch validation rejects the edits before verification or publication and never allows auto-merge

### Requirement: Deterministic blacklist-based safe auto-merge gate
When `autonomy.auto_merge` is set to `"safe"`, the system SHALL allow autonomous merge for verified, independently reviewed, conflict-free PRs **except** when the patch touches any configured `autonomy.require_human_merge_paths`, built-in high-risk structural patterns (database migrations, deployment/CI configs, Docker/infrastructure definitions), frozen self-repair safety paths, or when the project's auto-merge circuit breaker is tripped.

#### Scenario: Routine fix outside sensitive paths qualifies for safe auto-merge
- **WHEN** a PR touches ordinary application modules and unit tests, passes offline `verify`, independent `review`, and (if configured) `stage_verify_cmd`, and matches no `require_human_merge_paths` or structural blacklist patterns
- **THEN** `evaluate_auto_merge_eligibility` returns `eligible=True` and executes the multi-repo merge chain without waiting for manual operator approval

#### Scenario: Sensitive path or migration forces human merge approval
- **WHEN** a PR modifies a file matching `autonomy.require_human_merge_paths` (for example tariffs, limits, or authorization paths) or a database migration / deployment config file
- **THEN** `evaluate_auto_merge_eligibility` returns `eligible=False` with the matched paths and human-readable reason, leaves the PR in `published` (`ready_to_merge`), and notifies the operator for manual merge approval

#### Scenario: Tripped circuit breaker blocks autonomous merges until operator resets
- **WHEN** the project's SQLite circuit-breaker flag (`auto_merge_paused:<project_id>`) is active after a post-merge regression
- **THEN** `evaluate_auto_merge_eligibility` returns `eligible=False` with reason mentioning the tripped circuit breaker, even if all other checks pass

### Requirement: External pre-merge staging verification hook
When `autonomy.stage_verify_cmd` is configured in a trusted external profile, the system SHALL execute it before PR publication passing JSON task/patch context on stdin with timeout `autonomy.stage_verify_timeout_s`, and parse a JSON verdict (`ok`, `summary`, `details`, plus optional `infra_error`, `auth_expired`, `skipped`, and `screenshots`) from stdout.

#### Scenario: Passing staging verification enables safe auto-merge
- **WHEN** `stage_verify_cmd` exits 0 and returns `{"ok": true, "summary": "staging green"}`
- **THEN** the system records a confirmed `stage_verify` event, publishes the branch/PR, and proceeds to `evaluate_auto_merge_eligibility` and autonomous merge (if eligible)

#### Scenario: Failing staging verification blocks merge and surfaces logs
- **WHEN** `stage_verify_cmd` returns `{"ok": false, "summary": "500 on /endpoint"}` or exits non-zero with a permanent code/test failure
- **THEN** the system records a rejected `stage_verify` event with redacted output, does NOT publish or auto-merge the PR, and either triggers a fix retry (within attempt budget) or leaves the task for attention with the staging failure summary

#### Scenario: Infrastructure outage in staging verification defers task without burning code-fix attempts
- **WHEN** `stage_verify_cmd` times out, fails with SSH transport error (exit code 255 / connection refused), or returns `{"ok": false, "infra_error": true, "summary": "staging host unreachable"}`
- **THEN** the system records a `stage_verify` event with state `deferred`, preserves the workspace and `task_context`, marks the run `deferred_infra` with exponential backoff, leaves `internal_tasks.stage = "ready"`, does NOT consume code-fix retries, and retries automatically once the staging host recovers

#### Scenario: Extended verdict fields auth_expired, skipped, and screenshots are parsed safely
- **WHEN** any external verification hook emits `auth_expired: true`, `skipped: true`, or `screenshots: ["shot.png"]` in its JSON verdict
- **THEN** `run_external_check_hook` parses those fields into `ExternalHookResult` (automatically setting `infra_error=True` when `auth_expired=True` and `ok=False`), while remaining backwards-compatible with hooks that omit them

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

### Requirement: Quiet notifications for autonomous merges
When `autonomy.quiet_auto_merge_notifications` is enabled, the system SHALL NOT send verbose per-PR review prompts for autonomously merged PRs, and SHALL send immediate operator notifications only when a PR requires human merge approval, encounters a PR conflict / repeated crash, or fails post-merge verification.

#### Scenario: Autonomous merge stays quiet while human-gated PR notifies immediately
- **WHEN** `quiet_auto_merge_notifications = true` and one PR is auto-merged while another touches `require_human_merge_paths`
- **THEN** the auto-merged PR produces no verbose merge-request message, whereas the human-gated PR emits a concise operator notification including the matched sensitive paths
