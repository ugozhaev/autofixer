# Design

## Context

See [proposal.md](proposal.md) for motivation and scope.

Observed runtime deployment state (`source -> fact -> decision`):
- **Code inspection (`autofixer/workflows/supervisor.py`, `autofixer/cli.py`, `autofixer/core/runtime_deploy.py`):**
  - *Fact 1:* `deploy_runtime_update` is already locked (`runtime-deploy.lock`), idempotent (`up_to_date` without restarts), runs offline smoke checks, restarts allowlisted user systemd units, and rolls back automatically on failure. However, `SupervisorEngine` only invokes `runtime_deploy_hook` when a `self_repair` PR is detected as merged or unblocking a `self_repair_needed` dependency.
  - *Decision 1:* Add opt-in `auto_sync_branch: bool = False` to `RuntimeDeployConfig` and wire `auto_runtime_deploy_hook` into `SupervisorEngine` when `enabled and auto_sync_branch`. Because `autofixer-supervisor.timer` already runs every 3 minutes, direct operator pushes to `origin/main` are deployed automatically without adding webhooks or extra daemons.
- **Host desktop client inspection:**
  - *Fact 2:* External desktop client mods (e.g., Herdr Desktop `mods/<name>/main.js`) live outside `runtime_dir` as separate files and hot-reload automatically in place when saved on disk.
  - *Decision 2:* Add generic, opt-in `sync_files = [{ src = "...", dst = "..." }]` to `RuntimeDeployConfig` (keeping zero host-specific paths in the public repo). Sync atomically (`tmp` + `os.replace`) after smoke-check passes (and repair missing/stale destination files on `up_to_date`), and re-sync from `previous_sha` during rollback.

## Goals / Non-Goals

**Goals:**
- Opt-in automatic runtime updates for the trusted remote branch via the existing supervisor timer, preserving every safety invariant (`enabled=false` & `auto_sync_branch=false` by default, clean tree check, `--ff-only`, offline smoke check, allowlisted services, health verification, rollback).
- Safe, atomic, rollback-consistent synchronization of operator-configured client files from `runtime_dir` to external paths.

**Non-Goals:**
- Auto-merging unmerged PRs or deploying untrusted branches.
- Executing arbitrary post-deploy shell commands (only validated regular-file copies via `sync_files`).

## Decisions

### 1. Configuration Schema (`autofixer/core/runtime_deploy.py`)

Extend `RuntimeDeployConfig`:
- `auto_sync_branch: bool = False`
- `sync_files: tuple[SyncFileSpec, ...] = ()` where `SyncFileSpec(src: str, dst: Path)`:
  - Config validation in `load_runtime_deploy_config(...)`:
    - `sync_files` must be a list of `{src, dst}` tables.
    - `src` must be a non-empty relative POSIX path (`not Path(src).is_absolute()`, no `..` path parts, no null bytes).
    - `dst` must be a non-empty path string (expanded with `Path(dst).expanduser()`, cannot end with `/` or resolve to an existing directory).
- Extend `DeployResult` with `synced_files: tuple[str, ...] = ()` (included in `to_dict()`).
- Extend `get_runtime_deploy_status(...)` with `"auto_sync_branch": cfg.auto_sync_branch` and `"sync_files_count": len(cfg.sync_files)`.

### 2. Safe Atomic File Sync Helper (`_sync_configured_files`)

Inside `autofixer/core/runtime_deploy.py`:
- Runs under the exclusive `runtime-deploy.lock`.
- Pre-validates all `sync_files` entries before writing any destination:
  1. Rejects if `dst` resolves inside `runtime_dir` or inside any `forbidden_roots` (so syncing can never dirty the clean `runtime_dir` checkout or touch a self-repair sandbox!).
  2. Resolves `src_path = (root / spec.src).resolve()` and verifies `src_path.is_relative_to(root)`, `not (root / spec.src).is_symlink()`, and `src_path.is_file()`.
- For each entry:
  - Reads bytes from `src_path`; if `dst` already exists as a regular file with identical bytes, skips writing (prevents unnecessary hot-reload churn on `up_to_date` sweeps!).
  - Otherwise ensures `dst.parent` exists (`mkdir(parents=True, exist_ok=True)`), writes a sibling temp file `.autofixer-sync-<uuid>.tmp` in `dst.parent`, flushes, and atomically replaces `dst` via `os.replace(...)`.
- Invocation points in `deploy_runtime_update` & `finish_deferred_restart`:
  1. On `not update_available` (`up_to_date`): run `_sync_configured_files(...)` so a stale or newly configured client copy is brought up to date without restarting backend services.
  2. After `_run_smoke_check(...)` succeeds (before service restart): run `_sync_configured_files(...)`. If syncing fails (e.g., invalid/missing source or permission error), roll back `runtime_dir` to `previous_sha` (when `rollback_on_failure=True`) before restarting any services!
  3. Inside `_rollback_checkout(...)`: after `git reset --hard <previous_sha>`, run `_sync_configured_files(...)` best-effort so external client files roll back alongside the runtime checkout.

### 3. Supervisor Periodic Branch Sync (`autofixer/workflows/supervisor.py` & `autofixer/cli.py`)

- Add optional `auto_runtime_deploy_hook: Callable[[], dict[str, Any]] | None = None` parameter to `SupervisorEngine.__init__`.
- In `SupervisorEngine.sweep(apply=...)`, step `0b` (immediately after outbox replay, when `apply=True` and `self.auto_runtime_deploy_hook is not None`):
  - Call `res = self.auto_runtime_deploy_hook()`.
  - If `res.get("ok")`:
    - If `res.get("status") in ("deployed", "scheduled_restart")` or `res.get("synced_files")`: append `{"project_id": "autofixer-self", "task_key": "auto_sync", **res}` to `report["runtime_deploy"]`.
    - Also cache `"ok"` in the sweep's `_sr_deploy_done` guard when `res.get("status") in ("deployed", "up_to_date", "scheduled_restart")` so subsequent `self_repair` unblocks in the same sweep don't redundantly re-fetch `origin/main` seconds later!
  - If not `res.get("ok")`:
    - Append to `report["runtime_deploy"]` and `report["errors"]`, and notify operator once via `_notify_once(f"supervisor:runtime_auto_sync_failed:{res.get('target_sha') or 'head'}", ...)` (deduped by target SHA so an error doesn't spam every 3 minutes!).
- In `autofixer/cli.py` (`cmd_supervisor`):
  - Wire `auto_runtime_deploy_hook` ONLY when `deploy_cfg.enabled and deploy_cfg.auto_sync_branch` (calling `_runtime_deploy_call(dry_run=False, actor="supervisor", trigger="supervisor_auto_sync")`).

## Risks / Trade-offs

- **[Network blip during periodic `git fetch` in supervisor]** → Fails cleanly without mutating `runtime_dir` or restarting services; alert is deduped via `_notify_once` and automatically recovers on the next 3-minute sweep.
- **[Bad commit pushed directly to `main`]** → Offline smoke-check (`import` + `validate-profile`) catches broken syntax/imports before any service restart or file sync; post-restart systemd active + `/openapi.json` health check rolls back both `runtime_dir` and `sync_files` to `previous_sha`.
- **[`runtime_deploy.py` is in `SelfRepairGuard.FROZEN_SAFETY_PATTERNS`]** → Autonomous self-repair remains unable to modify `runtime_deploy.py` or weaken these checks; only operator-approved edits change it.

## Migration Plan

1. Zero schema migration needed (`state.db` uses existing `runtime_flags` and `events`).
2. Existing `execution.toml` files remain valid with `auto_sync_branch = false` and `sync_files = []` by default.
3. After pushing to `origin/main`, operator opts in via external `~/.config/autofixer/execution.toml` and runs `autofixer deploy-runtime` once to bootstrap the new supervisor code into the runtime checkout.
