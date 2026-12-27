## ADDED Requirements

### Requirement: Bounded Redacted Watched-Chat Message Buffer
The platform SHALL retain a bounded, redacted rolling buffer of non-bot text messages received in configured watched group chats (live ingestion and offline export backfill) with configurable retention (default 14 days), linking each created ticket to its originating `(platform, chat_id, message_id)` and tagging messages matching resolution cues (`is_resolution_hint`).

#### Scenario: Developer reply in watched chat is buffered without spawning a duplicate ticket
- **WHEN** a message in a watched chat creates ticket `PROJ-10` (linked to `(telegram, chat_1, msg_100)`) and a developer later replies in that thread with a resolution update (e.g., "fixed and deployed")
- **THEN** the reply is redacted and stored in the watched-chat buffer linked to the thread with `is_resolution_hint = true`
- **AND** it does not spawn a spurious duplicate bug ticket even if it contains project keywords.

#### Scenario: Export backfill populates buffered chat context and ticket links
- **WHEN** an operator runs offline Telegram export backfill with `apply = true`
- **THEN** imported root messages and their thread replies are redacted and recorded in the watched-chat buffer, and each newly created ticket is linked to its source `(telegram, chat_id, message_id)`.

#### Scenario: Secrets and PII are redacted before storage and old entries are pruned
- **WHEN** a watched-chat message contains tokens, credentials, phone numbers, or emails, or is older than the retention window
- **THEN** stored text and author metadata are sanitized via `redact_value` before writing to SQLite and entries older than the retention window are pruned automatically.
