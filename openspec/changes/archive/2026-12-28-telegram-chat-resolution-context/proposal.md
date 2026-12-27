# Proposal

## Why

Developers frequently post status updates and resolution confirmations directly in watched group chats (such as "fixed and deployed", "opened PR #...", or replies inside the original support thread) without updating every corresponding tracker ticket. Currently, watched-channel ingestion only keeps messages that trigger new ticket intake and discards non-matching replies and resolution updates, so Autofixer cannot tell that a ticket—or a group of similar tickets—was already reported as resolved in chat.

## What Changes

- **Rolling Watched-Chat Message Buffer (`messenger-channels`)**:
  - Persist a bounded, redacted rolling buffer of watched-chat messages in SQLite (`chat_messages`, 14-day retention by default) capturing `chat_id`, `message_id`, `reply_to_message_id`, `project_id`, linked `task_key`, redacted `author` and `text`, `is_resolution_hint`, and `created_at`.
  - Record all non-bot text messages received in watched chats (both live via `MessengerGateway` and offline via `import_telegram_export` backfill), link created tickets to their originating `(chat_id, message_id)`, and prevent developer resolution replies in an already-tracked thread from spawning spurious duplicate bug tickets.
- **Chat Resolution Context in Investigation and Plan Review (`staged-agentic-execution`)**:
  - Query thread replies for the current ticket's source message plus recent `is_resolution_hint` messages from the project's watched chats and inject them (redacted, bounded, treated as untrusted data) into Phase 1 investigation and independent `plan_review`.
  - Allow Phase 1 investigation to report `resolved_in_chat` (`{chat_id, message_id, reason}`) when a chat thread reply or project-chat announcement indicates the issue (and similar tickets) was already fixed or deployed, pausing the run in `awaiting_approval` (`kind = "resolved_in_chat"`) without modifying code or auto-closing to `DONE` (operator approval overrides and continues).

### Out of Scope / Deferred
- Reading historical Telegram messages prior to bot ingestion via MTProto/userbot APIs (Telegram Bot API only delivers real-time `getUpdates`; historical coverage uses existing Telegram Desktop JSON `backfill`).
- Automatically closing tracker tickets to `DONE` solely from a chat message without operator confirmation.

## Capabilities

### New Capabilities
<!-- None; extends existing messenger-channels and staged-agentic-execution capabilities. -->

### Modified Capabilities
- `messenger-channels`: Add bounded redacted watched-chat message buffering (live + backfill), ticket-to-message linking, and suppression of resolution replies from creating duplicate tickets.
- `staged-agentic-execution`: Provide redacted thread replies and recent project-chat resolution messages to Phase 1 investigation and `plan_review`, with `resolved_in_chat` early pause into `awaiting_approval` and operator override support.

## Impact

- Affected modules:
  - `autofixer/observability/store.py` (additive `chat_messages` table + record/link/query/prune helpers)
  - `autofixer/messengers/channels.py` (shared `RESOLUTION_HINT_RE` pattern helper)
  - `autofixer/messengers/base.py` (record watched-chat messages, link source message to created ticket, suppress resolution replies in tracked threads)
  - `autofixer/messengers/backfill.py` (populate `chat_messages` and ticket links during `apply=True` backfill)
  - `autofixer/workflows/stages.py`, `reviewer.py`, `engine.py` (pass `chat_updates`, support `resolved_in_chat` early pause and override)
- Zero breaking changes to existing profiles, channels configs, or SQLite databases.
