## MODIFIED Requirements

### Requirement: Two-step confirmed PR merge endpoint and post-merge hooks
The Service API and HTTP Control API SHALL expose `POST /api/v1/runs/{run_id}/merge` requiring `control` scope and `Idempotency-Key`. `confirm = false` SHALL run non-mutating preflight only; `confirm = true` SHALL merge PRs in `merge_order`, mark the run `merged`, emit an audit event, and run post-merge hooks. For `self_repair` runs when runtime deploy is enabled, runtime deployment SHALL succeed before `self_repair_needed` dependents are unblocked.

#### Scenario: Preflight returns readiness without merging any PR
- **WHEN** an operator with `control` scope sends `POST /api/v1/runs/<id>/merge` with `{"confirm": false}`
- **THEN** the API runs live `git merge-tree` conflict checks and provider status lookups, returns per-repo status, merge order, and any blockers, and performs zero remote merge calls.

#### Scenario: Confirmed merge aborts cleanly when any repository has conflicts
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and any repository in the run has merge conflicts or is unmergeable
- **THEN** the API aborts before merging any repository, returns `merged = false` with the exact blockers, and leaves the run status unchanged.

#### Scenario: Confirmed merge executes chain and unblocks waiting dependent tasks
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and all preflight checks pass
- **THEN** all PRs merge in `merge_order`, the run status updates to `merged`, an audit event records the operator actor, a sanitized summary comment is posted to the tracker task, and any dependent tasks waiting on that blocker transition back to `todo`.

#### Scenario: Confirmed merge of self-repair PR deploys runtime before unblocking dependents
- **WHEN** an operator confirms merge of a `self_repair` run and `[runtime.deploy].enabled = true`
- **THEN** the post-merge hook fast-forwards and smoke-checks the clean runtime checkout, schedules/runs service restarts, and unblocks `self_repair_needed` dependent tasks only when deployment succeeds.

#### Scenario: Failed runtime deploy after self-repair merge keeps dependents blocked
- **WHEN** an operator confirms merge of a `self_repair` run, `[runtime.deploy].enabled = true`, and runtime deployment fails or rolls back
- **THEN** the PR merge status remains `merged`, the post-merge result records the deploy failure, and tasks blocked by `self_repair_needed` remain waiting rather than re-running against stale code.

#### Scenario: Read-only token cannot trigger preflight or confirmed merge
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/runs/<id>/merge`
- **THEN** the API returns HTTP `403` and invokes no provider merge calls.

## ADDED Requirements

### Requirement: Runtime deploy status and control endpoint
`GET /api/v1/status` (`read` scope) SHALL include a sanitized `runtime_deploy` summary (`enabled`, `runtime_dir`, `current_sha`, `last_status`, `last_deployed_at`, `last_error`). The Service API and HTTP Control API SHALL also expose `POST /api/v1/runtime/deploy` requiring the `control` scope and supporting `Idempotency-Key` and `{"dry_run": bool}` to trigger an explicit operator runtime update from the trusted remote branch.

#### Scenario: Read-only token cannot invoke runtime deploy endpoint
- **WHEN** a client authenticated with a `read` or `intake` token sends `POST /api/v1/runtime/deploy`
- **THEN** the API returns HTTP `403` without executing any Git or service commands.

#### Scenario: Control token triggers dry-run or live runtime deploy
- **WHEN** a client authenticated with a `control` token sends `POST /api/v1/runtime/deploy` with `{"dry_run": true}`
- **THEN** the API returns the preflight deploy status (`current_sha`, `target_sha`, `update_available`, `clean`) without mutating the runtime checkout or restarting services.
