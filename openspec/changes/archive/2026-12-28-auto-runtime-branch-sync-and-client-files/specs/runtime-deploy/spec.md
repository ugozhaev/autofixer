# runtime-deploy Delta Specification

## MODIFIED Requirements

### Requirement: Opt-in clean runtime checkout configuration
The platform SHALL support an optional `[runtime.deploy]` section in `execution.toml` with `enabled = false` and `auto_sync_branch = false` by default. Operators MAY configure `runtime_dir`, trusted `remote`/`branch`, allowlisted user systemd `services`, optional `health_url`, `rollback_on_failure` (default `true`), `auto_sync_branch`, and `sync_files` (`[{src, dst}]`).

#### Scenario: Disabled by default preserves legacy behavior
- **WHEN** `execution.toml` omits `[runtime.deploy]` or sets `enabled = false`
- **THEN** no Git fetch, fast-forward update, file sync, or service restart is performed on PR merges or supervisor sweeps, and existing behavior remains unchanged.

#### Scenario: Runtime checkout is rejected if it overlaps a self-repair sandbox or has local edits
- **WHEN** `[runtime.deploy].enabled = true` and `runtime_dir` either points inside any `self_repair` repository clone or has uncommitted/untracked files (`git status --porcelain` non-empty)
- **THEN** runtime deployment aborts before mutating any refs, synced files, or services, records the redacted error in state and the event journal, and returns `deployed = false`.

## ADDED Requirements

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
