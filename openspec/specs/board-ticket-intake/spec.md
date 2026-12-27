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
