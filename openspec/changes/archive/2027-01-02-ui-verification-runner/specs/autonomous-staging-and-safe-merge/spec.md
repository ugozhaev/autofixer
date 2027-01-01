## MODIFIED Requirements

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
