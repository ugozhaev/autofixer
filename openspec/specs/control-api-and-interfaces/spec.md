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
