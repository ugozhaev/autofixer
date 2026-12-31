# autonomous-staging-and-safe-merge Specification

## Purpose

Provides deterministic risk gating, hard topic exclusion, external pre-merge staging verification, post-merge production monitoring with automatic revert and circuit breaker, and quiet operator notifications so Autofixer can safely auto-merge routine fixes while escalating only high-risk changes and regressions.

## ADDED Requirements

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
When `autonomy.stage_verify_cmd` is configured in a trusted external profile, the system SHALL execute the command after PR publication (before auto-merge) passing a JSON payload (`project_id`, `task_key`, `task_title`, `branch`, `repos`, `pr_urls`, `files`) via stdin with a bounded timeout (`autonomy.stage_verify_timeout_s`), and parse a JSON verdict (`{"ok": bool, "summary": str, "details": str}`) from stdout.

#### Scenario: Passing staging verification enables safe auto-merge
- **WHEN** `stage_verify_cmd` exits 0 and returns `{"ok": true, "summary": "staging green"}`
- **THEN** the system records a confirmed `stage_verify` event and proceeds to `evaluate_auto_merge_eligibility` and autonomous merge (if eligible)

#### Scenario: Failing staging verification blocks merge and surfaces logs
- **WHEN** `stage_verify_cmd` returns `{"ok": false, "summary": "500 on /endpoint"}` or exits non-zero or times out
- **THEN** the system records a rejected `stage_verify` event with redacted output, does NOT auto-merge the PR, and either triggers a fix retry (within attempt budget) or leaves the task for attention with the staging failure summary

#### Scenario: Command absence keeps default offline-only pipeline
- **WHEN** `autonomy.stage_verify_cmd` is empty or omitted
- **THEN** the pre-merge staging hook is skipped and existing behavior is preserved

### Requirement: Post-merge production verification, trust metrics, and automatic revert
When `autonomy.post_merge_check_cmd` is configured, the supervisor SHALL execute it at configured delay windows (`autonomy.post_merge_check_delays_min`, default `[15, 60]`) after each merged run (deduplicated per `(run_id, window_min)` in SQLite). On failure, the supervisor SHALL trip the project's auto-merge circuit breaker, alert the operator immediately, and (when `auto_revert_on_post_merge_failure` is enabled) create a revert PR or revert commit against the merged branch.

#### Scenario: Clean post-merge check increments project reliability telemetry
- **WHEN** a PR has been merged for at least 15 minutes and `post_merge_check_cmd` returns `{"ok": true, "summary": "0 errors"}`
- **THEN** the supervisor emits a confirmed `post_merge_check` event, marks that window checked in SQLite so it is not re-run, and exposes clean/total post-merge check counts in Control API statistics

#### Scenario: Post-merge regression trips circuit breaker, alerts operator, and initiates revert
- **WHEN** `post_merge_check_cmd` returns `{"ok": false, "summary": "fatal error in touched file"}`
- **THEN** the supervisor sets the project auto-merge pause flag (`auto_merge_paused:<project_id>`), emits a rejected `post_merge_check` event, creates a revert PR when `auto_revert_on_post_merge_failure=true` (recording revert outcome without crashing on Git/hosting errors), and sends a high-priority operator alert with the failure summary

### Requirement: Quiet notifications for autonomous merges
When `autonomy.quiet_auto_merge_notifications` is enabled, the system SHALL NOT send verbose per-PR review prompts for autonomously merged PRs, and SHALL send immediate operator notifications only when a PR requires human merge approval, encounters a PR conflict / repeated crash, or fails post-merge verification.

#### Scenario: Autonomous merge stays quiet while human-gated PR notifies immediately
- **WHEN** `quiet_auto_merge_notifications = true` and one PR is auto-merged while another touches `require_human_merge_paths`
- **THEN** the auto-merged PR produces no verbose merge-request message, whereas the human-gated PR emits a concise operator notification including the matched sensitive paths
