# Proposal

## Why

When an operator merges a `self_repair` pull request (either via two-step `Merge PRs` in the panel/bot or directly on the Git host), `autofixer` immediately marks the self-repair task `merged`/`DONE` and unblocks waiting dependent tasks back to `TO DO`, even though the running services have not yet updated to the merged commit. Furthermore, running live services directly from an active developer checkout blocks fast-forward updates whenever uncommitted local changes exist, causing newly unblocked tasks to immediately re-fail on stale code.

## What Changes

- **Dedicated clean runtime checkout and deploy module (`autofixer/core/runtime_deploy.py`)**:
  - Introduce an opt-in `[runtime.deploy]` configuration block in `execution.toml` (`enabled = false` by default) specifying a clean runtime Git directory (separate from both the developer workspace and the isolated `self_repair` sandbox clone), remote/branch (`origin`/`main`), allowlisted systemd user services to restart, smoke-check validation, optional health URL check, and automatic rollback on failure.
  - Provide a serialized, idempotent `deploy_runtime_update(...)` pipeline: verify clean working tree, `git fetch` + `git merge --ff-only`, run an offline Python import/profile smoke check against the updated checkout, restart allowlisted services (with detached delayed restart + health verification + automatic rollback to the prior commit SHA if restart/health fails), and record deploy status in SQLite `runtime_flags` and the event journal.
- **Freeze deploy logic from self-repair edits**:
  - Add `autofixer/core/runtime_deploy.py` to `FROZEN_SAFETY_PATTERNS` in `autofixer/workflows/self_repair.py` so autonomous `self_repair` runs can never alter deployment, smoke-check, or rollback guardrails.
- **Ordered post-merge deployment before unblocking `self_repair_needed` dependents**:
  - Update `merge_post_hook` (`autofixer/cli.py`) and `SupervisorEngine.sweep` (`autofixer/workflows/supervisor.py`) so that when a `self_repair` PR is merged by the operator (via Control API `Merge PRs` or detected as merged on the remote target branch) and `[runtime.deploy].enabled = true`, `deploy_runtime_update(...)` runs **before** unblocking tasks blocked by `self_repair_needed`.
  - If deployment fails or rolls back, keep `self_repair_needed` dependents blocked and emit an operator alert instead of releasing them onto stale code.
- **Operator-facing CLI and Control API hooks**:
  - Add CLI subcommand `autofixer deploy-runtime` (`--dry-run` / apply) so operators can also deploy manually pushed `origin/main` commits on demand.
  - Expose `runtime_deploy` status in `GET /api/v1/status` and add `POST /api/v1/runtime/deploy` (`control` scope, `Idempotency-Key`, `dry_run` option) in `ControlService` and HTTP/OpenAPI.
- **Clarify self-repair security boundary in specs and `AGENTS.md`**:
  - Explicitly distinguish autonomous `self_repair` execution (which remains strictly isolated, never auto-merges, and never auto-deploys unmerged code) from operator-approved post-merge runtime deployment of commits merged into the trusted target branch.

### Out of Scope / Deferred

- Autonomous self-merging or deploying unmerged `self_repair` PRs without human merge approval (strictly prohibited).
- Automatic synchronization or mutation of the developer's active working checkout (the developer checkout remains untouched; manual pushes to `origin/main` are deployed via `autofixer deploy-runtime` or `POST /api/v1/runtime/deploy`).
- Multi-host or container-orchestrator rolling deploys (scoped to local host systemd user services and pluggable restart command hooks).

## Capabilities

### New Capabilities
- `runtime-deploy`: Dedicated clean runtime checkout management, serialized fast-forward updates from the trusted target branch after operator-approved merges, offline smoke-check gating, detached service restart with health verification and automatic rollback, CLI `deploy-runtime`, and Control API status/trigger endpoints.

### Modified Capabilities
- `candidate-runners-and-workflows`: Clarify the `self-repair` invariant so autonomous self-repair execution still never auto-merges or auto-deploys, while allowing opt-in post-merge runtime deployment strictly after human merge to the target branch and freezing the deploy module against self-repair edits.
- `control-api-and-interfaces`: Extend post-merge hook behavior for `self_repair` runs to deploy the clean runtime checkout before unblocking `self_repair_needed` dependents, surface `runtime_deploy` state in `GET /api/v1/status`, and add `POST /api/v1/runtime/deploy` (`control` scope, idempotent).
- `incident-diagnostics`: Ensure `SupervisorEngine` triggers runtime deployment when detecting externally merged `self_repair` PRs (before unblocking `self_repair_needed` dependents) and alerts the operator without unblocking when runtime deployment fails or rolls back.

## Impact

- **Core & workflows**: `autofixer/core/runtime_deploy.py` (new), `autofixer/workflows/self_repair.py`, `autofixer/workflows/supervisor.py`, `autofixer/cli.py`.
- **Control API**: `autofixer/control/service.py`, `autofixer/control/http.py`.
- **Docs & specs**: `AGENTS.md` (clarify post-merge operator-approved deploy boundary), `STATE.md`.
- **Tests**: `tests/core/test_runtime_deploy.py` (new), `tests/monitors/test_monitors_and_self_repair.py`, `tests/workflows/test_supervisor.py`, `tests/control/test_control_api.py`.
- **External operator setup (outside this repo)**: Clean runtime clone (e.g. `~/.local/share/autofixer/runtime`), `[runtime.deploy]` section in `~/.config/autofixer/execution.toml`, and systemd user units pointing to the runtime checkout.
