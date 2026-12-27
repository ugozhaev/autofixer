# control-api-and-interfaces Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Unified Command/Query Service API
All control, query, approval, intake, and subscription operations SHALL be exposed through a single typed internal Service API in `autofixer/control/`. CLI commands, HTTP endpoints, Web UI, Herdr desktop mod, messengers, and MCP tools SHALL delegate to this Service API rather than duplicating business logic or mutating state files directly.

#### Scenario: Action from messenger and Web UI enforces identical policy and auditing
- **WHEN** an operator approves a feature plan via Telegram or via the Web UI
- **THEN** both invoke the same Service API approval command with an idempotency key, transition the run once, and emit the same journal audit event

### Requirement: Versioned HTTP/OpenAPI + SSE Control API with scoped auth
The system SHALL expose a versioned HTTP Control API (`/api/v1/*`) with:
- Auto-generated OpenAPI 3.1 schema (`GET /openapi.json`);
- Real-time Server-Sent Events stream (`GET /api/v1/events`);
- Scoped bearer token authentication (`read`, `intake`, `control`);
- `Idempotency-Key` support on all mutating endpoints;
- Default loopback or Tailscale interface binding;
- Strict prohibition of endpoints that weaken project profiles or execute arbitrary host commands.

#### Scenario: Read-only token cannot trigger control mutations
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/control/pause`
- **THEN** the API returns HTTP `403` and does not pause any worker

#### Scenario: Duplicate mutating request with same idempotency key is safe
- **WHEN** a client retries `POST /api/v1/runs/<id>/approve` with the same `Idempotency-Key`
- **THEN** the API returns the same successful outcome without executing the transition twice

### Requirement: Built-in Web UI and optional Herdr desktop mod client
The `autofixer control` server SHALL serve a lightweight built-in Web UI over `/api/v1/*` and SSE showing active/recent runs, per-project status, budgets, quarantined tasks, multi-repo diffs, and approval/pause actions. An optional standalone client mod specification/bundle for `herdr-app` SHALL consume the same HTTP Control API for compact desktop status and quick actions without becoming a required dependency of core.

#### Scenario: Web UI reflects live run state via SSE
- **WHEN** a run transitions from `verifying` to `awaiting_approval`
- **THEN** the Control API broadcasts the sanitized event over SSE and the Web UI updates the run status and surfaces the approve/reject controls without manual reload

### Requirement: Messenger gateway with whitelist auth and idea formalization
The system SHALL support pluggable messenger adapters (starting with Telegram) enforcing a strict operator allowlist of user/chat IDs. Authorized operators SHALL be able to query status, pause/resume projects, approve/reject pending plans, record raw ideas into an inbox, and request formalization of a message into a structured board ticket (with optional confirmation before board creation).

#### Scenario: Unauthorized messenger sender is ignored
- **WHEN** a message arrives from a user ID not listed in the configured allowlist
- **THEN** the gateway rejects it silently (or with a generic denial), executes no commands, and leaks no project or task information

#### Scenario: Authorized operator submits a task via messenger
- **WHEN** an authorized operator sends a bug or feature description via messenger
- **THEN** the intake pipeline sanitizes and structures the description into a draft ticket, routes it to the target board/project, and either creates it on the board or asks for one-click confirmation per policy

### Requirement: MCP server adapter over Service API
The system SHALL provide an MCP server interface (`autofixer mcp`) exposing read, intake, and control tools backed directly by the Service API and respecting the same token scopes and safety restrictions.

#### Scenario: External AI client queries status and submits an idea via MCP
- **WHEN** an authorized MCP client invokes `autofixer_status` or `autofixer_submit_intake`
- **THEN** the MCP adapter calls the corresponding Service API operation, validates arguments against its JSON Schema, and returns sanitized structured output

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
