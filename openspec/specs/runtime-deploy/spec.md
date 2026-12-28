# runtime-deploy Specification

## Purpose

TBD - created by archiving change self-repair-runtime-deploy. Update Purpose after archive.

## Requirements

### Requirement: Opt-in clean runtime checkout configuration
The platform SHALL support an optional `[runtime.deploy]` section in `execution.toml` with `enabled = false` and `auto_sync_branch = false` by default. Operators MAY configure `runtime_dir`, trusted `remote`/`branch`, allowlisted user systemd `services`, optional `health_url`, `rollback_on_failure` (default `true`), `auto_sync_branch`, and `sync_files` (`[{src, dst}]`).

#### Scenario: Disabled by default preserves legacy behavior
- **WHEN** `execution.toml` omits `[runtime.deploy]` or sets `enabled = false`
- **THEN** no Git fetch, fast-forward update, file sync, or service restart is performed on PR merges or supervisor sweeps, and existing behavior remains unchanged.

#### Scenario: Runtime checkout is rejected if it overlaps a self-repair sandbox or has local edits
- **WHEN** `[runtime.deploy].enabled = true` and `runtime_dir` either points inside any `self_repair` repository clone or has uncommitted/untracked files (`git status --porcelain` non-empty)
- **THEN** runtime deployment aborts before mutating any refs, synced files, or services, records the redacted error in state and the event journal, and returns `deployed = false`.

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

### Requirement: Opt-in periodic branch auto-sync in supervisor sweeps
When both `enabled = true` and `auto_sync_branch = true` are configured, `SupervisorEngine.sweep(apply=True)` SHALL run the serialized runtime deploy pipeline once per sweep against the trusted `remote/branch`, staying a no-op without restarts when already up to date and alerting the operator once on failure.

#### Scenario: Supervisor auto-deploys newly pushed commits on tracked remote branch
- **WHEN** `[runtime.deploy]` sets `enabled = true` and `auto_sync_branch = true`, a new fast-forward commit exists on `origin/main`, and the supervisor runs a live sweep (`apply=True`)
- **THEN** the supervisor executes the locked runtime deploy pipeline, updates `runtime_dir`, runs offline smoke checks, restarts allowlisted services, and records the deploy result in the sweep report.

#### Scenario: Auto-sync disabled leaves direct pushes untouched during supervisor sweeps
- **WHEN** `[runtime.deploy]` sets `enabled = true` and `auto_sync_branch = false` (default) and no `self_repair` PR was merged
- **THEN** the supervisor sweep performs zero runtime deploys for direct remote branch pushes.

#### Scenario: Failed auto-sync notifies operator without crashing supervisor sweep
- **WHEN** automatic branch sync fails (e.g. non-fast-forward history or failed smoke check) during a supervisor sweep
- **THEN** the error is recorded in `report["errors"]`, a redacted alert is emitted via `_notify_once`, and the rest of the supervisor sweep completes normally.

### Requirement: Validated atomic sync of external client files with rollback parity
When `[runtime.deploy].sync_files` is configured, runtime deployment SHALL validate that every `src` resolves to a regular file inside `runtime_dir` without traversal or symlink escape and every `dst` lies outside `runtime_dir` and forbidden sandboxes. Changed files SHALL be copied atomically only after smoke checks pass (or on `up_to_date` drift) and re-synced from `previous_sha` upon rollback.

#### Scenario: Valid client file is atomically synced after smoke check and rolled back on failure
- **WHEN** `sync_files` maps a tracked file inside `runtime_dir` to an external destination path and deployment succeeds
- **THEN** the destination file is atomically updated to match the new commit; if a subsequent health check fails and triggers rollback to `previous_sha`, the destination file is restored to match `previous_sha`.

#### Scenario: Path traversal or symlink escape in sync_files is rejected before mutating runtime
- **WHEN** `sync_files` specifies a `src` with `..` or absolute path, a symlink escaping `runtime_dir`, or a `dst` pointing inside `runtime_dir` or a forbidden sandbox
- **THEN** configuration loading or deployment fails closed without copying any files or restarting services.
