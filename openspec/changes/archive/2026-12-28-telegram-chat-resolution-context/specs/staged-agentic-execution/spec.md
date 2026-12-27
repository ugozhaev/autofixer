## ADDED Requirements

### Requirement: Watched-chat resolution context in Phase 1 investigation and plan review
When Phase 1 read-only investigation or independent `plan_review` runs for a ticket, the platform SHALL supply redacted thread replies for that ticket's originating chat message (if any) plus recent resolution-hint messages from the project's watched chats, treated as untrusted data.

#### Scenario: Investigation detects resolution announced in chat and pauses for confirmation
- **WHEN** Phase 1 investigation determines from a thread reply or a recent project-chat resolution announcement that the ticket (or a group of equivalent tickets) has already been fixed or deployed and sets `resolved_in_chat`
- **THEN** the workflow engine stops before editing code, pauses the run in `awaiting_approval` with `kind = "resolved_in_chat"` citing the redacted chat snippet and author, emits a `dedup:paused` journal event, and never auto-closes the ticket to `DONE`.

#### Scenario: Operator approval overrides chat-resolution pause
- **WHEN** an operator approves a `resolved_in_chat` approval record and the ticket is re-run
- **THEN** the workflow engine honors the override and proceeds with normal planning and implementation.
