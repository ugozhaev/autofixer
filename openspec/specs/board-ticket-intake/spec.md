# board-ticket-intake Specification

## Purpose

TBD - created by archiving change messenger-channel-intake. Update Purpose after archive.

## Requirements

### Requirement: End-to-End Board Ticket Creation from ControlService Intake
`ControlService.submit_intake(..., create_ticket=True)` SHALL formalize sanitized incoming text and create a ticket on the target project's configured board adapter (`Vibe`, `GitHub Issues`, or `Forgejo Issues`) with merged project and rule labels.

#### Scenario: Channel ticket intake creates a board ticket and records idea
- **WHEN** a watch rule with `mode = "ticket"` matches a message for a configured project
- **THEN** the service SHALL formalize the redacted text, call the project's tracker `create_task` with the configured labels and task type, store the `ticket_key` in the SQLite `ideas` table, and return the created `ticket_key`

#### Scenario: Unknown project fails cleanly
- **WHEN** `submit_intake(..., create_ticket=True)` targets an unconfigured `project_id`
- **THEN** the service SHALL raise a clear validation error without creating partial records

### Requirement: Vibe Tracker create_task Contract Compliance
`VibeTracker.create_task` MUST send `projectKey`, `teamId`, `title`, `description`, `contentFormat = "markdown"`, `type`, `column`, `labelIds`, and a non-empty `idempotencyKey` matching the Vibe MCP schema.

#### Scenario: Creating a Vibe ticket with team and labels
- **WHEN** `VibeTracker.create_task` is called with a title, description, labels, and task type
- **THEN** the MCP payload SHALL include `teamId` from profile configuration, `labelIds` for labels, `contentFormat = "markdown"`, and an `idempotencyKey` of at least 8 characters

### Requirement: Automatic Intent and Cross-Project Intake Analysis and Routing
When `ControlService.submit_intake` runs with `create_ticket=True` and an empty `project_id` (or `dry_run=True`), the system SHALL analyze the redacted text to classify both `intent` (`ticket`, `idea`, or `ambiguous`) and target `project_id`, `work_type`, `complexity`, `confidence`, and `rationale`.

#### Scenario: High-confidence actionable ticket auto-routes to matched board
- **WHEN** `submit_intake(..., project_id="", create_ticket=True)` classifies text as `intent = "ticket"` for a configured project with `confidence >= 0.75`
- **THEN** the system SHALL formalize the redacted text, create the ticket on that project's board, record `project_id` and `ticket_key` on the `ideas` row, and return `action: "ticket_created"`, `routed_automatically: true`, `ticket_key`, `project_id`, and `classification`

#### Scenario: High-confidence raw idea saves to inbox without creating a board ticket
- **WHEN** `submit_intake(..., project_id="", create_ticket=True, auto_intent=True)` classifies text as `intent = "idea"` with `confidence >= 0.75`
- **THEN** the system SHALL save the redacted text in the `ideas` table (without calling any tracker `create_task`) and return `action: "saved_idea"`, `routed_automatically: true`, `idea`, and `classification`

#### Scenario: Dry-run analysis previews intent, routing, and draft without mutating state
- **WHEN** `submit_intake(..., dry_run=True)` is called with or without `project_id`
- **THEN** the system SHALL return `analyzed: true`, `classification` (including `intent`, `project_id`, `confidence`, `rationale`), `ambiguous`, `candidates`, and a formalized `draft` without creating any ticket, idea row, or approval

### Requirement: Ambiguous Routing Approval and Confirmation
When auto-routing cannot deterministically choose intent or a single project (`intent == "ambiguous"`, `confidence < 0.75`, unmatched project ID, or unavailable classifier), the system SHALL save the idea and create a pending `intake_routing` approval instead of creating a ticket on an unconfirmed board.

#### Scenario: Ambiguous intake creates pending intake_routing approval
- **WHEN** `submit_intake(..., project_id="", create_ticket=True)` yields `intent == "ambiguous"`, `confidence < 0.75`, or no valid target project
- **THEN** the system SHALL store the idea with an empty `ticket_key`, create a pending approval with `kind = "intake_routing"` containing the suggested project, intent, confidence, rationale, redacted text, and candidate projects, and return `action: "needs_clarification"`, `routed_automatically: false`, and `pending_approval_id`

#### Scenario: Approving intake_routing materializes the board ticket; rejecting keeps it as an idea
- **WHEN** an operator approves a pending `intake_routing` approval (optionally supplying an explicit `project_id` override)
- **THEN** the system SHALL formalize and create the ticket on the selected project's board, update the linked `ideas` row with `project_id` and `ticket_key`, and return `ticket_key` and `ticket_url`; when rejected, the idea SHALL remain in the inbox with no board ticket created

### Requirement: Immediate Board Queue Sync and Secret Rejection on Ticket Intake
Ticket intake SHALL reject raw secrets before invoking any LLM or tracker adapter, and newly created board tickets SHALL be upserted into `board_queue_items` immediately so they appear in the control task feed without waiting for the next poll cycle.

#### Scenario: Raw secret in intake text is rejected before LLM or tracker calls
- **WHEN** `submit_intake` receives text containing a raw credential or secret token
- **THEN** the service SHALL raise a validation error without calling the classifier, formalizer, or tracker adapter and without persisting the secret

#### Scenario: Newly created ticket is visible in task feed immediately
- **WHEN** a board ticket is created via `submit_intake(..., create_ticket=True)` or approved `intake_routing`
- **THEN** the system SHALL upsert the ticket into `board_queue_items` under the target project's `board_id` with its initial todo column status
