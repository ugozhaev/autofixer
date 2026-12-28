# Spec Delta: observability-and-sanitization

## MODIFIED Requirements

### Requirement: Mandatory sanitization at all trust boundaries
Ticket intake, model prompts, comments, and candidate source validation SHALL NOT reject or mask task content or source code literals during normal workflow execution (`autonomy.sanitize_tickets` defaults to `false`). Source validation (`validate_source_text`) SHALL reject only binary/null-byte content so benign source code handling tokens or credentials never fails with false positives.

#### Scenario: Ticket containing customer phone number is blocked from model prompt
- **WHEN** `autonomy.sanitize_tickets = true` is explicitly enabled and a task description contains a phone number or token
- **THEN** the system redacts the fragment in place without rejecting the ticket.

#### Scenario: Default mode passes tickets and source code without sanitization rejections
- **WHEN** `autonomy.sanitize_tickets` is at its default `false` and a ticket or candidate source patch contains support logs, phones, or code literals mentioning `token`/`password`
- **THEN** the workflow passes ticket text verbatim and `validate_source_text` accepts all valid UTF-8 source files without false-positive rejections.
