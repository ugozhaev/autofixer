## ADDED Requirements

### Requirement: Two-step confirmed PR merge endpoint and post-merge hooks
The Service API and HTTP Control API SHALL expose `POST /api/v1/runs/{run_id}/merge` requiring the `control` scope and supporting `Idempotency-Key`. Requests with `confirm = false` SHALL perform a non-mutating preflight check only; requests with `confirm = true` SHALL re-verify conflicts and PR mergeability, merge PRs sequentially in `merge_order`, update run status to `merged`, emit an audit event, and execute post-merge hooks (tracker comment and unblocking waiting dependent tasks).

#### Scenario: Preflight returns readiness without merging any PR
- **WHEN** an operator with `control` scope sends `POST /api/v1/runs/<id>/merge` with `{"confirm": false}`
- **THEN** the API runs live `git merge-tree` conflict checks and provider status lookups, returns per-repo status, merge order, and any blockers, and performs zero remote merge calls.

#### Scenario: Confirmed merge aborts cleanly when any repository has conflicts
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and any repository in the run has merge conflicts or is unmergeable
- **THEN** the API aborts before merging any repository, returns `merged = false` with the exact blockers, and leaves the run status unchanged.

#### Scenario: Confirmed merge executes chain and unblocks waiting dependent tasks
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and all preflight checks pass
- **THEN** all PRs merge in `merge_order`, the run status updates to `merged`, an audit event records the operator actor, a sanitized summary comment is posted to the tracker task, and any dependent tasks waiting on that blocker transition back to `todo`.

#### Scenario: Read-only token cannot trigger preflight or confirmed merge
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/runs/<id>/merge`
- **THEN** the API returns HTTP `403` and invokes no provider merge calls.

### Requirement: Two-step Merge controls in Web UI, Herdr mod, and Telegram
The Web UI, Herdr desktop mod, and Telegram gateway SHALL require explicit two-step operator confirmation before merging a published run's PRs: step 1 triggers preflight (`confirm = false`) and displays the merge order and readiness/blockers; step 2 requires an explicit confirmation click (`confirm = true`) to execute the merge.

#### Scenario: Telegram inline two-step merge confirmation
- **WHEN** an authorized operator clicks `Смерджить PR` on a ready-PR alert in Telegram
- **THEN** the gateway runs preflight (`confirm = false`) and replies with the merge order, conflict status, and inline `Подтвердить мердж` / `Отмена` buttons, executing `confirm = true` only after the operator clicks `Подтвердить мердж`.
