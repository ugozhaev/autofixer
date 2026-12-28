# llm-routing-and-vpn Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Isolated author execution without repository or tool access
All LLM provider invocations (except host-bound OAuth CLI providers explicitly isolated in an empty sandbox directory with tool execution rejected) SHALL run inside the dedicated `author` container with read-only root filesystem, dropped Linux capabilities, no mounted repository checkout, no access to controller secrets/profiles, and disabled agentic tool execution. All inputs are passed as untrusted JSON data and responses are validated strictly against JSON Schema.

#### Scenario: Model attempts tool call or returns invalid schema
- **WHEN** a provider emits a tool-call event or returns output that violates the stage JSON Schema
- **THEN** the controller rejects the response, records accounting metadata without persisting unsafe raw output as accepted state, and never executes any command requested by the model

### Requirement: Per-project model routing and complexity-based escalation
`models.toml` SHALL support an optional `[defaults]` table (`worker`, `reviewer`, `reviewer_fallback`, `fast`) inherited by project profiles. Profiles SHALL support a single reliable `worker` model (alongside `reviewer` and optional `fast`) while remaining backwards-compatible with legacy `low`/`medium`/`high`/`planner`/`triage` fields. `ModelRouter` SHALL resolve live SQLite runtime overrides (per-project -> global -> profile -> catalog defaults) without service restarts.

#### Scenario: Simple bug escalates only after cheaper tier fails
- **WHEN** a legacy project profile defines distinct `low`/`medium`/`high` tiers without an explicit `worker` tier and `escalation = true`
- **THEN** attempt 1 runs on the starting complexity tier and subsequent attempts escalate up the ladder while recording provider, model, tokens, and cost.

#### Scenario: Single reliable worker model runs directly without weak-tier retries
- **WHEN** a project inherits or configures `worker` (via `models.toml [defaults]`, profile `[models]`, or live runtime override)
- **THEN** execution uses that reliable `worker` tier directly on attempt 1 without cycling through weaker tiers.

#### Scenario: Live runtime model switch takes effect immediately
- **WHEN** an operator sets a global or per-project runtime override changing `worker` or `reviewer` to another tier from `models.toml`
- **THEN** the next LLM invocation uses the overridden tier immediately without editing TOML files or restarting services, and clearing the override reverts immediately.

#### Scenario: Unknown tier in runtime override is rejected fail-closed
- **WHEN** a runtime model override requests a tier name that does not exist in `models.toml`
- **THEN** the Control API rejects the request with HTTP 400 and leaves existing overrides unchanged.

### Requirement: Separate stronger reviewer on unified multi-repo diff
Before publishing changes (and after candidate verification passes), the system SHALL invoke a separate reviewer step using an independent prompt context and a reviewer model configured independently of the executor (typically a stronger model). For multi-repo changes, the reviewer SHALL receive the unified diff across all affected repositories together with the task summary and verification results.

#### Scenario: Stronger reviewer rejects subtle cross-repo contract mismatch
- **WHEN** candidate tests pass locally but the reviewer detects an API contract mismatch between `api` and `web` diffs and returns a structured rejection with concrete findings
- **THEN** the workflow does not publish the branch, feeds the reviewer's sanitized findings into the next repair attempt (if attempts and budget remain), or stops and reports failure

### Requirement: Budgets, concurrency limits, and kill-switch
The system SHALL enforce configurable limits on attempts per task, cost/tokens per task, daily cost/tokens per project and globally, and maximum concurrent runs per project and globally. An operator SHALL be able to trigger an immediate global or per-project pause (kill-switch) via Control API or messenger.

#### Scenario: Project daily budget exhaustion stops new LLM calls
- **WHEN** a project reaches its configured daily token or cost budget
- **THEN** the system refuses further LLM calls for that project, leaves unclaimed tasks untouched on the board, and emits a budget-exhausted alert

#### Scenario: Emergency kill-switch halts active workflow before next stage
- **WHEN** the operator activates pause/kill-switch while a task is between stages
- **THEN** the worker aborts before invoking the next LLM stage or publication step and transitions the run to a paused/cancelled state cleanly

### Requirement: First-class VPN and proxy routing for LLM access
The system SHALL natively support routing LLM traffic through `proxy` mode (`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` and `NO_PROXY`, globally or per provider) or `vpn-sidecar` mode (an isolated VPN container with externally mounted config to which `author` attaches exclusively so traffic fails closed if the tunnel drops). VPN/proxy settings SHALL NEVER apply to `candidate`.

#### Scenario: Fail-closed preflight blocks task claim when required VPN is down
- **WHEN** a provider policy sets `require_vpn = true` and the configured proxy or VPN sidecar health/route check fails during preflight
- **THEN** the worker does not claim tasks from any board requiring that provider, switches to read-only/waiting state, and emits a VPN-unavailable alert
