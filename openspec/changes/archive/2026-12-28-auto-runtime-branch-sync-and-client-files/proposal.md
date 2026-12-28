# Proposal

## Why

Currently, `[runtime.deploy]` only runs automatically when a `self_repair` PR is merged via the supervisor or panel merge hook. Direct operator pushes to the tracked remote branch (`origin/main`) leave the clean runtime checkout behind until manually deployed, and external desktop client files (such as a Herdr panel mod copy) are not kept in sync with the runtime checkout.

## What Changes

- **Opt-in automatic remote branch sync in Supervisor (`auto_sync_branch`):**
  - Add `auto_sync_branch` boolean option (default `false`) to `[runtime.deploy]` in `execution.toml`.
  - When both `enabled = true` and `auto_sync_branch = true`, `SupervisorEngine.sweep(apply=True)` checks the tracked remote branch once per sweep via `deploy_runtime_update` (`trigger="supervisor_auto_sync"`), performing a locked fast-forward, offline smoke-check, service restart, and health-checked rollback whenever new commits appear on `remote/branch`, while remaining a fast no-op (`up_to_date`) when already current.
- **Opt-in atomic client file sync (`sync_files`) with rollback parity:**
  - Add optional `sync_files` array of `{ src = "<relpath>", dst = "<path>" }` entries to `[runtime.deploy]` in `execution.toml`.
  - Validate that every `src` is a safe relative path resolving to a regular file inside `runtime_dir` (rejecting traversal and symlink escapes) and every `dst` lies outside `runtime_dir` and any forbidden sandbox roots.
  - After offline smoke checks pass (or on `up_to_date` when a destination is missing or out of sync), atomically copy changed `sync_files` via temp file + `os.replace` so hot-reloading clients (such as Herdr Desktop mods) refresh in place.
  - On any rollback to `previous_sha`, re-sync `sync_files` from `previous_sha` so synced client files stay version-matched with the rolled-back backend.
- **Status visibility & example config:**
  - Include `auto_sync_branch` and `synced_files` in deploy results and `get_runtime_deploy_status(...)`.
  - Document the opt-in `[runtime.deploy]` options in `examples/execution.toml`.

### Out of Scope / Deferred

- Auto-merging unmerged pull requests or deploying from non-trusted branches (strictly forbidden by safety invariants).
- Webhook-driven push listeners (polling via the existing supervisor timer avoids opening new inbound endpoints).
- Modifying host-local operator configuration (`~/.config/autofixer/execution.toml`) inside repository commits (operator applies host config separately after merge/push).

## Capabilities

### New Capabilities

_(None — all requirements extend the existing `runtime-deploy` capability.)_

### Modified Capabilities

- `runtime-deploy`: Extend `[runtime.deploy]` configuration with opt-in `auto_sync_branch` (supervisor periodic fast-forward deploy of tracked remote branch) and `sync_files` (validated atomic file synchronization after smoke-check and upon rollback).

## Impact

- **Core & CLI:** `autofixer/core/runtime_deploy.py`, `autofixer/workflows/supervisor.py`, `autofixer/cli.py`, `examples/execution.toml`.
- **Tests:** `tests/core/test_runtime_deploy.py`, `tests/workflows/test_supervisor.py`, `tests/test_repo_hygiene.py`.
