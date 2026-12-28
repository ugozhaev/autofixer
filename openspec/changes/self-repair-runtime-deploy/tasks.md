# Tasks

## 1. Echelon 1 — Core Runtime Deploy Module & Safety Freeze

- [x] 1.1 Implement `autofixer/core/runtime_deploy.py` with `RuntimeDeployConfig`, `load_runtime_deploy_config`, `get_runtime_deploy_status`, and locked `deploy_runtime_update` (clean-tree & forbidden-root validation, `git fetch --no-tags` + `git merge --ff-only`, offline import/profile smoke check, synchronous & detached self-service restart helper with post-restart health probe, automatic rollback to `previous_sha` on smoke-check or health failure, and SQLite `runtime_flags` + `EventJournal` persistence). Add `tests/core/test_runtime_deploy.py` covering disabled mode, up-to-date idempotency, fast-forward deploy, dirty-tree / forbidden-root / non-ff rejection, smoke-check rollback, detached self-restart scheduling, and post-restart health-failure rollback, and verify in Docker via `bash check.sh all`.
- [x] 1.2 Add `"autofixer/core/runtime_deploy.py"` to `FROZEN_SAFETY_PATTERNS` in `autofixer/workflows/self_repair.py`, update `AGENTS.md` to clarify the boundary between autonomous self-repair execution and operator-approved post-merge runtime deployment, and extend `tests/monitors/test_monitors_and_self_repair.py` to assert `SelfRepairGuard.validate_patch` rejects edits to `autofixer/core/runtime_deploy.py`. Verify via `bash check.sh all`.

## 2. Echelon 2 — Post-Merge Hook, Supervisor Ordering, CLI & Control API

- [x] 2.1 Wire `runtime_deploy` into `autofixer/cli.py`: add `autofixer deploy-runtime` (`--execution`, `--profiles-dir`, `--state-dir`, `--dry-run`, plus internal `--finish-restart` detached helper flags), and update `merge_post_hook` so `self_repair` merges run `deploy_runtime_update` (with detached self-restart for `autofixer-control.service`) **before** unblocking `self_repair_needed` dependent tasks (keeping dependents waiting when deploy fails or rolls back). Verify via unit tests in `tests/control/test_control_api.py` and `bash check.sh all`.
- [x] 2.2 Wire `runtime_deploy_hook` into `SupervisorEngine` (`autofixer/workflows/supervisor.py` and `autofixer/cli.py`) so externally merged `self_repair` PRs (and retries when a prior deploy failed while dependents remain waiting) trigger synchronous runtime deployment before unblocking `self_repair_needed` dependents, alerting the operator and keeping dependents blocked on failure. Add tests in `tests/workflows/test_supervisor.py` and verify via `bash check.sh all`.
- [x] 2.3 Expose `runtime_deploy` status in `ControlService.get_status` (`GET /api/v1/status`) and add `ControlService.deploy_runtime` + `POST /api/v1/runtime/deploy` (`control` scope, `Idempotency-Key`, `dry_run` flag, OpenAPI 3.1 schema) in `autofixer/control/service.py`, `autofixer/control/http.py`, and `autofixer/cli.py`. Add scope/idempotency/dry-run/apply tests in `tests/control/test_control_api.py` and verify via `bash check.sh all`.

## 3. Echelon 3 — Verification & Host Runtime Cutover

- [x] 3.1 Run full Docker verification (`bash check.sh all`, including `tests/test_repo_hygiene.py`), update `STATE.md`, and validate the OpenSpec change with `openspec validate self-repair-runtime-deploy`.
- [ ] 3.2 Perform host cutover outside this repository (only after operator confirms pushing desired `main` commits): initialize clean `~/.local/share/autofixer/runtime` clone on `origin/main`, add `[runtime.deploy]` to `~/.config/autofixer/execution.toml` and `autofixer/core/runtime_deploy.py` to `autofixer-self.toml` `forbidden_paths`, switch `~/.config/systemd/user/autofixer-*.service` to `%h/.local/share/autofixer/runtime`, reload/restart systemd services, and verify `autofixer deploy-runtime --dry-run` and `GET /api/v1/status` report `enabled: true` and active `current_sha`.

## Workflow follow-up

- Archive the completed change via `openspec archive self-repair-runtime-deploy --yes` after all tracked tasks pass verification.
