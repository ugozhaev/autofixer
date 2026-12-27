# messenger-channels Specification

## Purpose

TBD - created by archiving change messenger-channel-intake. Update Purpose after archive.

## Requirements

### Requirement: External Channel Watch Configuration
The platform SHALL load group-chat watch rules strictly from trusted external operator configuration (`execution.toml` or an external channels file) without embedding chat IDs, domain keywords, or routing topics inside the core repository.

#### Scenario: Multiple watch rules on one shared chat
- **WHEN** external configuration defines two watch rules bound to the same `chat_id` targeting different `project_id`s
- **THEN** the gateway SHALL evaluate each enabled rule in order and route a matching message to the matched rule's target project without requiring multiple bot instances

#### Scenario: Missing or symlinked external channels file
- **WHEN** a configured channels file path is a symlink or unreadable
- **THEN** startup SHALL fail closed with a validation error

### Requirement: Strict Intake-Only Isolation for Non-Admin Senders
Watched channels with `allow_any_sender = true` MUST restrict non-administrator participants exclusively to the `intake` scope and MUST NEVER allow control mutations or admin commands.

#### Scenario: Non-admin sends a matching report in a watched chat
- **WHEN** a user not in `allowed_user_ids` posts a message matching an enabled watch rule with `allow_any_sender = true`
- **THEN** the message SHALL be processed under `intake` scope only and acknowledged according to the rule's reply policy

#### Scenario: Non-admin sends a control command in a watched chat
- **WHEN** a user not in `allowed_user_ids` sends `/pause`, `/resume`, `/approve`, `/reject`, `/status`, or `/task` in a watched chat
- **THEN** the gateway SHALL ignore the command without executing any control action or sending a reply

### Requirement: Deterministic and Optional LLM Relevance Filtering
Channel watch rules SHALL support `keywords` (regex/substring include and exclude patterns), `llm` (isolated triage-tier relevance classification), and `hybrid` (pre-filter plus LLM confirmation) modes while ignoring bot senders, empty service messages, and messages shorter than `min_length`.

#### Scenario: Non-matching group chatter is silently ignored
- **WHEN** a message in a watched group chat does not satisfy the rule's include patterns, matches an exclude pattern, or fails LLM relevance threshold
- **THEN** no idea or ticket SHALL be created and no reply SHALL be posted to the chat

#### Scenario: Bot or service messages are ignored
- **WHEN** an update comes from another bot (`is_bot = true`) or contains no text or caption
- **THEN** the adapter SHALL skip intake processing without replying

#### Scenario: Matching message receives targeted reply
- **WHEN** a message matches a watch rule with `reply_to_message = true`
- **THEN** the adapter SHALL reply using `reply_to_message_id` formatted from `reply_template` including the created ticket key or idea reference

### Requirement: Targeted Historical Message Capture via Reply Command
Authorized operators SHALL be able to capture an older group-chat message into the intake pipeline by replying to it with `/intake [project_id]` or forwarding it directly to the bot.

#### Scenario: Operator replies with /intake to an earlier message
- **WHEN** an authorized operator replies to an existing group message with `/intake` (optionally specifying a `project_id`)
- **THEN** the gateway SHALL extract the replied message's text, deduplicate by the original `(chat_id, message_id)`, run intake for the resolved project, and reply with the created reference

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
