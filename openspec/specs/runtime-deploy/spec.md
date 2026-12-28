# runtime-deploy Specification

## Purpose

TBD - created by archiving change self-repair-runtime-deploy. Update Purpose after archive.

## Requirements

### Requirement: Opt-in clean runtime checkout configuration
The platform SHALL support an optional `[runtime.deploy]` configuration section in `execution.toml` with `enabled = false` by default. When enabled, the operator specifies a dedicated clean runtime Git directory (`runtime_dir`), trusted remote and branch (`remote`/`branch`), an allowlist of user systemd services (`services`), optional health-check URL (`health_url`), and rollback toggle (`rollback_on_failure`, default `true`).

#### Scenario: Disabled by default preserves legacy behavior
- **WHEN** `execution.toml` omits `[runtime.deploy]` or sets `enabled = false`
- **THEN** no Git fetch, fast-forward update, or service restart is performed on PR merges or supervisor sweeps, and existing behavior remains unchanged.

#### Scenario: Runtime checkout is rejected if it overlaps a self-repair sandbox or has local edits
- **WHEN** `[runtime.deploy].enabled = true` and `runtime_dir` either points inside any `self_repair` repository clone or has uncommitted/untracked files (`git status --porcelain` non-empty)
- **THEN** runtime deployment aborts before mutating any refs or restarting any service, records the redacted error in state and the event journal, and returns `deployed = false`.

### Requirement: Serialized fast-forward update with offline smoke-check and rollback
When runtime deployment runs against a clean `runtime_dir`, it SHALL acquire an exclusive file lock under `<state_dir>/leases/`, record `previous_sha`, execute `git fetch --no-tags <remote> <branch>` and `git merge --ff-only <remote>/<branch>`, and execute an offline smoke check against the updated `runtime_dir` before restarting any service.

#### Scenario: Already up-to-date checkout is idempotent
- **WHEN** `runtime_dir` `HEAD` already equals `<remote>/<branch>` after `git fetch`
- **THEN** deployment returns `status = "up_to_date"` and `deployed = true` without restarting services.

#### Scenario: Non-fast-forward history is refused without force reset
- **WHEN** `<remote>/<branch>` cannot be fast-forwarded from `runtime_dir` `HEAD`
- **THEN** `git merge --ff-only` fails safely, `runtime_dir` remains on `previous_sha`, no service is restarted, and deployment returns `deployed = false`.

#### Scenario: Failed smoke check rolls back immediately before service restart
- **WHEN** fast-forward succeeds to `new_sha` but the offline smoke check fails with a non-zero exit code
- **THEN** `runtime_dir` is immediately rolled back to `previous_sha` (`git reset --hard <previous_sha>`), no service is restarted, a `runtime_deploy` failure event with `rolled_back = true` is recorded, and deployment returns `deployed = false`.

### Requirement: Safe detached service restart with post-restart health check and rollback
After smoke checks pass, runtime deployment SHALL restart only allowlisted user systemd services, delegating self-restart of `autofixer-control.service` to a detached helper so the active HTTP response completes cleanly. If any service fails active or `health_url` verification within timeout and `rollback_on_failure = true`, deployment SHALL roll back `runtime_dir` to `previous_sha`, restart the services again, and record the rollback.

#### Scenario: Control API completes response before detached self-restart
- **WHEN** runtime deployment is triggered from inside `autofixer-control.service`
- **THEN** the HTTP call returns its structured deploy response before the detached helper restarts `autofixer-control.service`, and `autofixer-control.service` comes back active on `new_sha`.

#### Scenario: Unhealthy service after restart triggers automatic rollback
- **WHEN** `autofixer-control.service` fails its post-restart active/health probe within the configured timeout
- **THEN** the deploy helper resets `runtime_dir` back to `previous_sha`, restarts the allowlisted services on `previous_sha`, records `last_status = "rolled_back"` in `runtime_flags`, and emits a `runtime_deploy` rollback event.

### Requirement: Explicit operator CLI for on-demand runtime deployment
The CLI SHALL provide `autofixer deploy-runtime` accepting `--execution`, optional `--profiles-dir`, and `--dry-run`. In `--dry-run` mode it SHALL fetch and report current vs target SHA and clean-tree readiness without mutating `runtime_dir` or restarting services; without `--dry-run` it SHALL execute the full locked deploy pipeline so operators can deploy manually pushed `origin/main` commits on demand.

#### Scenario: Dry-run reports pending commits without mutating runtime
- **WHEN** an operator runs `autofixer deploy-runtime --execution <path> --dry-run`
- **THEN** the command prints JSON with `current_sha`, `target_sha`, `update_available`, and `clean`, leaving `runtime_dir` and running services untouched.
