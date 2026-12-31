# Tasks

## 1. Echelon 1 — Worker Classification Resilience & Autonomy Profile Schema

- [x] 1.1 Guard `classifier.classify()` in `autofixer/cli.py` against transient provider/network/container errors (log redacted `classify` rejected event, leave candidate stage intact, continue poll cycle) and add unit test in `tests/trackers/test_trackers_and_poller.py` verifying a classifier timeout does not crash the worker or block subsequent bound tasks.
- [x] 1.2 Extend `AutonomyPolicy` in `autofixer/core/models.py` and validation in `autofixer/core/profiles.py` with `auto_merge = "safe"`, `forbidden_topics`, `stage_verify_cmd`, `stage_verify_timeout_s`, `post_merge_check_cmd`, `post_merge_check_delays_min`, `auto_revert_on_post_merge_failure`, and `quiet_auto_merge_notifications`; add schema validation tests in `tests/core/test_profiles_and_security.py`.

## 2. Echelon 2 — Risk Blacklist Gate, Topic Exclusion & Pre-Merge Staging Hook

- [x] 2.1 Implement `autofixer/workflows/hooks.py` (`run_external_check_hook`) for running trusted external check commands with JSON stdin/stdout, bounded timeout, and redacted output; add unit tests covering JSON pass/fail, non-JSON fallback, and timeout handling.
- [x] 2.2 Extend `evaluate_auto_merge_eligibility` in `autofixer/vcs/merge.py` with `DEFAULT_HIGH_RISK_MERGE_PATTERNS` (migrations, SQL, CI/deploy configs), `staging_passed`, `circuit_breaker_tripped`, and `prod_files_count`/`test_files_count` metrics; add unit tests in `tests/workflows/test_bugfix_engine.py` verifying routine fixes pass `"safe"` auto-merge while sensitive paths, migrations, failed staging, or a tripped circuit breaker require human merge.
- [x] 2.3 Wire `forbidden_topics` pre-check (deferring matching tickets before editing with zero repo mutations) and `stage_verify_cmd` execution (after PR publication, before auto-merge) in `autofixer/workflows/engine.py`; verify via workflow tests in `tests/workflows/test_bugfix_engine.py`.

## 3. Echelon 3 — Post-Merge Production Check, Auto-Revert, Circuit Breaker & Quiet Alerts

- [x] 3.1 Implement `create_revert_pr_chain` in `autofixer/vcs/merge.py` (clean Git worktree revert onto `revert/<key>-<short_id>` branch + PR via hosting provider, never force-pushing) and add unit tests using local Git repos and fake hosting provider.
- [x] 3.2 Extend `SupervisorEngine.sweep()` in `autofixer/workflows/supervisor.py` to execute deduplicated `post_merge_check_cmd` windows after merge, record trust telemetry (`post_merge_check` confirmed/rejected), trip `auto_merge_paused:<project_id>` and invoke `create_revert_pr_chain` + high-priority alert on regression, and support `quiet_auto_merge_notifications`; add unit tests in `tests/workflows/test_supervisor.py`.
- [x] 3.3 Expose `auto_merge_paused` and `post_merge_stats` (`passed`, `failed`) in `ControlService` (`autofixer/control/service.py`) and add `POST /api/v1/projects/{id}/autonomy/resume-auto-merge` endpoint in `autofixer/control/http.py` to reset the circuit breaker; add Control API tests in `tests/control/test_control_api.py`.

## 4. Verification

- [x] 4.1 Run full Docker verification (`bash check.sh all`) confirming all unit/integration tests, `docker compose config`, and `test_repo_hygiene.py` (zero internal URLs/credentials/project names) pass cleanly.
- [x] 4.2 Update `STATE.md` (<= 100 lines) with the delivered autonomous staging and safe auto-merge capabilities.

## Workflow follow-up

- Archive the change via `openspec archive autonomous-staging-and-safe-merge --yes` once verification passes.
- Outside this public repository (in `~/.config/autofixer/`), configure project profiles (`forbidden_paths` / `forbidden_topics` for billing/payments, `require_human_merge_paths` for tariffs/limits/auth, external `stage_verify_cmd` and `post_merge_check_cmd` scripts) and enable `auto_merge = "safe"`.
