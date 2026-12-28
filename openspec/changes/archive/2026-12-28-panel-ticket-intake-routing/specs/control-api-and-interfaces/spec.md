# Delta Specification: control-api-and-interfaces

## ADDED Requirements

### Requirement: Intake Analysis Preview and Routing Approval Override HTTP Contract
The HTTP Control API SHALL extend `POST /api/v1/intake` (`intake` scope, `Idempotency-Key`) to accept `create_ticket`, `auto_intent`, `dry_run`, `task_type`, and `labels`, and SHALL extend `POST /api/v1/approvals/{approval_id}/approve` (`control` scope) to accept an optional `project_id` override when finalizing an `intake_routing` approval.

#### Scenario: HTTP intake supports dry-run analysis, idea classification, and auto-routed ticket creation
- **WHEN** an `intake`-scoped client sends `POST /api/v1/intake` with `{"source": "web-ui", "text": "...", "project_id": "", "dry_run": true}` followed by `create_ticket: true, auto_intent: true`
- **THEN** the first call returns HTTP `200` with intent/routing analysis and draft preview without side effects, and the second call returns HTTP `200` with `action` (`ticket_created`, `saved_idea`, or `needs_clarification`) and routing metadata

#### Scenario: Read-only token cannot invoke intake or routing approval
- **WHEN** a `read`-scoped client sends `POST /api/v1/intake` or `POST /api/v1/approvals/{id}/approve`
- **THEN** the API SHALL return HTTP `403` without invoking classification or board writes

#### Scenario: Approving intake_routing via HTTP with explicit project override
- **WHEN** a `control`-scoped client sends `POST /api/v1/approvals/{id}/approve` with `{"project_id": "proj-b"}`
- **THEN** the API SHALL create the ticket on `proj-b`'s board and return the created `ticket_key` and `project_id`

### Requirement: Analyzer-First Ticket and Idea Creation in Web UI, Telegram Mini App, and Herdr Mod
The Web UI (also serving the Telegram Mini App) and Herdr desktop mod SHALL provide a top-level `+ Тикет` flow where operators submit free-form text without needing to know project IDs, run analyzer intent and project routing by default (supporting ticket creation, idea saving, dry-run preview, and optional manual override), resolve ambiguous routing inline (project ticket vs keep as idea), and always display a clear report of the action taken.

#### Scenario: Operator submits text from Web UI, Telegram Mini App, or Herdr and sees action report
- **WHEN** an operator opens `+ Тикет`, enters free-form text without choosing a project, and submits
- **THEN** the panel SHALL report whether a ticket was created (with target project, rationale, and clickable link), an idea was saved to inbox (with rationale and optional promote-to-ticket action), or clarification is needed, refresh the task feed on ticket creation, and support Telegram Mini App back navigation

#### Scenario: Operator resolves ambiguous routing inline in the panel
- **WHEN** submitting text returns `needs_clarification` with a pending `intake_routing` approval
- **THEN** the panel SHALL display the analyzer's suggestion, rationale, one-click project choices, and a «Сохранить как идею» option, and SHALL report the final action once the operator chooses

### Requirement: Analyzer-First Messenger Intake and Action Reporting
The messenger gateway SHALL route authorized operator plain-text messages in private chats, `/task <text>`, and project-less `/intake` requests through automatic intent and project analysis without requiring `project_id`, ask via inline buttons (candidate projects + keep as idea) when unclear, and always reply with a clear summary of the action taken.

#### Scenario: Private message or /task auto-routes to ticket or idea and reports outcome
- **WHEN** an authorized operator sends a plain-text message in a private chat or `/task <text>` and the analyzer confidently classifies it as a ticket or an idea
- **THEN** the gateway SHALL execute the corresponding action via `submit_intake` and reply with a clear Russian report stating where it was placed (project, ticket key and link, or ideas inbox) and the routing rationale

#### Scenario: Ambiguous messenger intake offers inline project and idea buttons
- **WHEN** analyzer-first messenger intake returns `needs_clarification` with a pending `intake_routing` approval
- **THEN** the gateway SHALL reply with the analyzer's rationale and inline buttons to create a ticket in a chosen project or keep the item as an idea in inbox, and SHALL send a confirmation report after the operator clicks a button
