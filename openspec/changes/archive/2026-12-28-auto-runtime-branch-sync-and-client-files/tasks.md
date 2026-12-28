# Tasks

## 1. Echelon 1 — `runtime_deploy.py` Opt-In `auto_sync_branch` & Atomic `sync_files`

- [x] 1.1 Extend `RuntimeDeployConfig`, `load_runtime_deploy_config(...)`, `DeployResult`, and `get_runtime_deploy_status(...)` in `autofixer/core/runtime_deploy.py` with `auto_sync_branch: bool = False` and validated `sync_files: tuple[SyncFileSpec, ...] = ()`, plus atomic `_sync_configured_files(...)` invoked after smoke checks, on `up_to_date` drift, and on rollback; document in `examples/execution.toml` and verify config validation, traversal/symlink rejection, atomic sync, idempotency, and rollback parity in `tests/core/test_runtime_deploy.py` inside Docker.

## 2. Echelon 2 — Supervisor Periodic Auto-Sync Wiring (`supervisor.py` & `cli.py`)

- [x] 2.1 Add optional `auto_runtime_deploy_hook` to `SupervisorEngine` (`autofixer/workflows/supervisor.py`) executed once per live sweep (`apply=True`) with deduplicated failure alerts and shared sweep guard, and wire it in `autofixer/cli.py` strictly when `deploy_cfg.enabled and deploy_cfg.auto_sync_branch`; verify auto-sync success, disabled default no-op, and failure alerting without crashing sweep in `tests/workflows/test_supervisor.py` inside Docker.

## 3. Echelon 3 — Full Docker Verification & State Update

- [x] 3.1 Run `bash check.sh all` in Docker, verify `test_repo_hygiene.py` reports 0 leaks, and update `STATE.md` (`<= 100` lines).

## Workflow follow-up

- Archive `auto-runtime-branch-sync-and-client-files` via `openspec archive auto-runtime-branch-sync-and-client-files --yes` after full verification passes.
- After pushing to `origin/main`, enable `auto_sync_branch = true` and `sync_files` in external `~/.config/autofixer/execution.toml` and run `autofixer deploy-runtime` once to update the live runtime and desktop mod immediately.
