# chat-history-backfill Specification

## Purpose

TBD - created by archiving change messenger-channel-intake. Update Purpose after archive.

## Requirements

### Requirement: Offline Telegram Desktop History Import
The CLI SHALL provide `autofixer import-chat` to process Telegram Desktop JSON history exports (`result.json`) through the same channel filtering, redaction, formalization, and idempotency pipeline used for live messages.

#### Scenario: Dry-run preview produces no external mutations
- **WHEN** an operator runs `autofixer import-chat --file result.json --channel <id> --since <date>` without `--apply`
- **THEN** the command SHALL evaluate exported messages, report matched candidates and skipped counts as JSON, and create zero ideas, zero board tickets, and zero Telegram replies

#### Scenario: Apply mode creates idempotent tickets without duplicates
- **WHEN** an operator runs `autofixer import-chat --apply` twice against the same JSON export
- **THEN** the first run SHALL create tickets and store idempotency keys `msg:telegram:<chat_id>:<message_id>`, and the second run SHALL skip already-imported messages without creating duplicate tickets

### Requirement: Structured Text Extraction and Noise Guardrails
The importer MUST normalize Telegram Desktop mixed text arrays (plain strings and rich text entities), respect `--since` and `--limit`, ignore service/non-message entries, and redact secrets or PII before persistence or LLM calls.

#### Scenario: Mixed text entity array and caption normalization
- **WHEN** an exported message contains a list of strings and `{"type": "link", "text": "..."}` objects
- **THEN** the importer SHALL concatenate the text segments in order and evaluate the normalized string against channel filters

### Requirement: Opt-In Backfill Chat Replies
Backfill runs MUST NOT reply to historical messages in the live chat unless `--reply` is explicitly passed, and reply failures on missing/deleted messages MUST NOT abort ticket creation.

#### Scenario: Default backfill runs silently in chat
- **WHEN** `autofixer import-chat --apply` runs without `--reply`
- **THEN** matched tickets SHALL be created on the configured board without calling Telegram `sendMessage`
