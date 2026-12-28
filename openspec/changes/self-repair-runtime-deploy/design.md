# Design

## Context

See `proposal.md` for motivation. Today:
- All local systemd user services (`autofixer-control`, `autofixer-worker`, `autofixer-supervisor`, `autofixer-telegram`, `autofixer-telegram-mcp`) run directly from the developer's active checkout, which frequently has uncommitted local changes.
- `autofixer-self` operates in an isolated clone (`<state_dir>/self-repair-clone`) and publishes PRs to `origin/main`.
- When an operator merges a `self_repair` PR via `ControlService.merge_run_prs(..., confirm=True)` or directly on GitHub, `merge_post_hook` (`autofixer/cli.py`) and `SupervisorEngine.sweep` (`autofixer/workflows/supervisor.py`) immediately unblock `self_repair_needed` dependent tasks back to `TO DO`, causing the worker to pick them up against the old running code.

## Goals / Non-Goals

**Goals:**
- Separate the live runtime checkout (`runtime_dir`, tracking clean `origin/main`) from both the developer workspace and `self-repair-clone`.
- Guarantee that any operator-merged `self_repair` PR (merged via `Merge PRs` or directly on GitHub) updates `runtime_dir`, passes an offline smoke check, and restarts allowlisted services **before** `self_repair_needed` dependent tasks are unblocked.
- Provide automatic rollback to `previous_sha` if either the offline smoke check or post-restart service health check fails.
- Support explicit on-demand deployment of manually pushed `origin/main` commits via CLI (`autofixer deploy-runtime`) and Control API (`POST /api/v1/runtime/deploy`).
- Preserve the self-repair security boundary: autonomous `self_repair` runs never auto-merge, never touch `runtime_dir`, and cannot edit `autofixer/core/runtime_deploy.py`.

**Non-Goals:**
- Never auto-merge or deploy unmerged `self_repair` branches.
- Never mutate or stash the developer's working checkout.
- No multi-host orchestration or zero-downtime blue/green proxy; brief (~1-2s) control API restart is acceptable for single-host local operation.

## Architecture & Module Contracts

### 1. Configuration (`execution.toml` → `RuntimeDeployConfig`)
Add optional `[runtime.deploy]` table in `execution.toml` (parsed in `autofixer/core/runtime_deploy.py`, loaded by `autofixer/cli.py`):

```toml
[runtime.deploy]
enabled = false
runtime_dir = "~/.local/share/autofixer/runtime"
remote = "origin"
branch = "main"
services = ["autofixer-control.service", "autofixer-telegram.service"]
self_service = "autofixer-control.service"
health_url = "http://127.0.0.1:8420/openapi.json"
health_timeout_s = 25
restart_delay_s = 1
rollback_on_failure = true
```

Validation rules:
- `services`: strict regex `[a-zA-Z0-9_.@-]+\.service` (no shell metacharacters, no arbitrary commands).
- `remote` / `branch`: strict Git ref identifier regex (no `..`, no whitespace, no leading `-`).
- `runtime_dir`: resolved path; must NOT overlap any `self_repair` profile repository path.
- `health_url`: optional `http://` or `https://` URL (loopback/local control API).

### 2. Core Deploy Module (`autofixer/core/runtime_deploy.py`)
Data types:
- `RuntimeDeployConfig` (frozen dataclass)
- `DeployResult` (frozen dataclass): `ok: bool`, `status: Literal["disabled", "up_to_date", "deployed", "scheduled_restart", "dry_run", "failed", "rolled_back"]`, `previous_sha: str`, `target_sha: str`, `rolled_back: bool`, `restarted_services: tuple[str, ...]`, `error: str`, `to_dict() -> dict[str, Any]`

Key functions:
- `load_runtime_deploy_config(exec_cfg: dict[str, Any]) -> RuntimeDeployConfig`
- `get_runtime_deploy_status(cfg: RuntimeDeployConfig, store: StateStore) -> dict[str, Any]` — reads current `HEAD` SHA of `runtime_dir` (read-only) plus persisted `runtime_flags` (`runtime_deploy:last_sha`, `runtime_deploy:last_status`, `runtime_deploy:last_at`, `runtime_deploy:last_error`).
- `deploy_runtime_update(cfg, *, store, journal, state_dir, profiles_dir=None, forbidden_roots=(), dry_run=False, actor="system", trigger="manual", caller_unit="", run_cmd=..., health_probe=..., spawn_detached=...) -> DeployResult`:
  1. Acquire exclusive `fcntl.flock` lock on `<state_dir>/leases/runtime-deploy.lock`.
  2. Validate `runtime_dir` exists, is a Git repo, is not inside `forbidden_roots` (all `self_repair` repo roots), and has clean `git status --porcelain`.
  3. Record `previous_sha = git rev-parse HEAD`.
  4. `git fetch --no-tags <remote> <branch>` and `target_sha = git rev-parse FETCH_HEAD`.
  5. If `dry_run`: return `DeployResult(ok=True, status="dry_run", previous_sha=previous_sha, target_sha=target_sha, ...)`.
  6. If `previous_sha == target_sha`: persist `last_status = "up_to_date"` and return `ok=True, status="up_to_date"`.
  7. Run `git merge --ff-only FETCH_HEAD`. On failure, record error and return `ok=False, status="failed"`.
  8. Run offline smoke check in subprocess with `PYTHONPATH=<runtime_dir>`, `PYTHONDONTWRITEBYTECODE=1`, `cwd=<runtime_dir>`:
     - `python3 -B -c "import autofixer.cli, autofixer.control.service, autofixer.workflows.engine, autofixer.workflows.supervisor"`
     - If `profiles_dir` is provided: `python3 -B -m autofixer.cli validate-profile --profiles-dir <profiles_dir>`
  9. If smoke check fails and `rollback_on_failure`:
     - Execute `git reset --hard <previous_sha>`, persist `last_status = "rolled_back"`, emit `runtime_deploy` `failed` event, return `ok=False, status="rolled_back", rolled_back=True`.
  10. Restart services:
     - Partition `cfg.services` into `other_services` (not `caller_unit`) and `deferred_self` (`caller_unit` when present in `cfg.services`).
     - Restart `other_services` synchronously (`systemctl --user restart <unit>`). Verify `systemctl --user is-active <unit>`.
     - If `deferred_self` is non-empty (invoked from inside `autofixer-control.service`): spawn a detached subprocess (`start_new_session=True`, running `python3 -B -m autofixer.cli deploy-runtime --finish-restart ...`) that sleeps `restart_delay_s` (default 1s) so the HTTP response finishes cleanly, restarts `deferred_self`, polls `is-active` + `health_url` up to `health_timeout_s`, and on failure rolls back `runtime_dir` to `previous_sha`, restarts all `cfg.services`, and writes `last_status = "rolled_back"` to `state.db`.
     - If `deferred_self` is empty (invoked from `supervisor` or CLI): restart all `cfg.services` synchronously, poll `is-active` + `health_url`, and roll back synchronously on failure.

### 3. Security Guardrail (`autofixer/workflows/self_repair.py`)
- Add `"autofixer/core/runtime_deploy.py"` to `FROZEN_SAFETY_PATTERNS`.
- `SelfRepairGuard.validate_profile` continues to forbid `self_repair` repos from pointing inside `live_install_root`.

### 4. Post-Merge & Supervisor Ordering (`autofixer/cli.py`, `autofixer/workflows/supervisor.py`)
- **`merge_post_hook` in `autofixer/cli.py`**:
  - When `prof.mode == "self_repair"` and `deploy_cfg.enabled`:
    - Call `deploy_runtime_update(..., caller_unit=deploy_cfg.self_service, trigger="merge_post_hook", actor=actor)`.
    - Attach `"runtime_deploy": res.to_dict()` to `post_merge`.
    - Only iterate and unblock `self_repair_needed` dependents if `res.ok` is `True`.
- **`SupervisorEngine` in `autofixer/workflows/supervisor.py`**:
  - Accept optional `runtime_deploy_hook: Callable[[str, str], dict[str, Any]] | None = None` (wired in `autofixer/cli.py` when `deploy_cfg.enabled`, with `caller_unit=""` so restarts + health verification complete synchronously inside the supervisor sweep).
  - When `SupervisorEngine.sweep(apply=True)` detects `all(c.already_merged for c in checks)` for a `self_repair` run:
    - Invoke `runtime_deploy_hook(pid, tk)` and record the result in `report["runtime_deploy"]`.
    - Persist `runtime_deploy:verified_sha` / check `deploy_ok`; only allow section `3a-sr` (`self_repair_needed` unblocking) to unblock dependents for `self_repair:<pid>:<tk>` when deployment succeeded (or when `runtime_deploy_hook` is `None`).
    - On deploy failure, append to `report["errors"]` and emit a deduplicated operator alert (`notify`) without unblocking dependents.
  - Also handle the case where a `self_repair` run was already marked `merged` (e.g. deploy previously failed transiently and is retried on the next sweep while dependents are still `waiting`): retry `runtime_deploy_hook` once per sweep before unblocking!

### 5. Control API & CLI (`autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/cli.py`)
- `ControlService.__init__`: add optional `runtime_deploy_handler: Callable[[bool, str], dict[str, Any]] | None = None` and `runtime_deploy_status_handler: Callable[[], dict[str, Any]] | None = None`.
- `GET /api/v1/status`: include `"runtime_deploy"` dict when handler is present (or `{"enabled": False}`).
- `POST /api/v1/runtime/deploy` (`control` scope, `Idempotency-Key` supported): body `{"dry_run": false}` → calls `runtime_deploy_handler(dry_run, auth.actor)`. Documented in `build_openapi_spec()`.
- CLI subcommand `deploy-runtime`:
  - `--execution`, `--profiles-dir`, `--state-dir`, `--dry-run`
  - Internal detached helper flags `--finish-restart --previous-sha <sha> --target-sha <sha>` (executed by the detached restart helper spawned from `autofixer-control.service`).

## Decisions

1. **Dedicated clean runtime checkout (`~/.local/share/autofixer/runtime`) over updating developer checkout**
   - *Rationale:* Developer checkout frequently holds uncommitted changes; fast-forward updates there fail unpredictably. A clean clone tracking `origin/main` guarantees deterministic updates and safe `git reset --hard <previous_sha>` rollbacks without risking developer work.
   - *Alternative considered:* Pulling in the developer checkout only when clean. Rejected because uncommitted dev edits would silently disable self-repair rollout.

2. **Detached restart helper for `autofixer-control.service` self-restart**
   - *Rationale:* Calling `systemctl --user restart autofixer-control.service` synchronously inside `POST /api/v1/runs/{id}/merge` or `POST /api/v1/runtime/deploy` kills the process before the HTTP response is sent. A 1-second delayed detached helper lets the HTTP response finish cleanly, restarts the unit, verifies `/openapi.json`, and rolls back if unhealthy.
   - *Alternative considered:* Leaving restart only to `autofixer-supervisor.timer` (up to 3 min delay). Rejected because operator requested immediate rollout after merge, and `worker.timer` runs every 2 min.

3. **Retryable deploy gate for `self_repair_needed` unblocking**
   - *Rationale:* Unblocking dependent tasks before `runtime_dir` has updated causes immediate re-crashes on stale code. Gating unblock on `deploy_res.ok` (and retrying in `SupervisorEngine` if a transient fetch/network error occurred) guarantees dependents only resume once fixed code is live.

## Risks / Trade-offs

- **[Risk] Detached restart helper fails after `merge_post_hook` already unblocked dependents** → Mitigation: Smoke check (import + `validate-profile`) runs synchronously *before* unblocking; `autofixer-worker.timer` runs every 2 minutes as a fresh process on `runtime_dir`, so even if `autofixer-control` takes 2 seconds to restart, `runtime_dir` already holds validated code, and if `autofixer-control` fails post-restart health check it automatically rolls back and alerts.
- **[Risk] Developer forgets that local edits in dev checkout are not active until pushed/deployed** → Mitigation: `GET /api/v1/status` and `autofixer deploy-runtime --dry-run` clearly display `runtime_dir` and `current_sha`, and `autofixer deploy-runtime` provides a single-command deploy after `git push`.
- **[Risk] External `self_repair` PR tries to weaken deploy rollback checks** → Mitigation: `autofixer/core/runtime_deploy.py` is added to `FROZEN_SAFETY_PATTERNS` in `SelfRepairGuard` and in the external `autofixer-self.toml` `forbidden_paths`.

## Migration Plan (Host Cutover, External to Repo)

1. Push desired local changes to `origin/main` (explicit user step).
2. Create clean clone: `git clone <origin-url> ~/.local/share/autofixer/runtime` on `main`.
3. Update `~/.config/autofixer/execution.toml` with `[runtime.deploy]` (`enabled = true`, `runtime_dir = "~/.local/share/autofixer/runtime"`, `services = ["autofixer-control.service", "autofixer-telegram.service"]`, `health_url = "http://127.0.0.1:8420/openapi.json"`).
4. Add `"autofixer/core/runtime_deploy.py"` to `forbidden_paths` in `~/.config/autofixer/profiles/personal/autofixer-self.toml`.
5. Update `~/.config/systemd/user/autofixer-*.service` (`WorkingDirectory` and `PYTHONPATH` to `%h/.local/share/autofixer/runtime`), run `systemctl --user daemon-reload`, restart services, and verify `autofixer deploy-runtime --dry-run` + `GET /api/v1/status`.
6. **Rollback:** Point systemd units back to `<dev-checkout-dir>`, `daemon-reload`, and restart services.
