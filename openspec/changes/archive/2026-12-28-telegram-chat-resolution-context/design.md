# Design

## Context

See `proposal.md`. Telegram Bot API (`getUpdates`) only delivers real-time updates after the bot is in a group; it provides no search/history API. Historical chats can only be ingested via existing Telegram Desktop JSON export (`autofixer/messengers/backfill.py`).

## Goals / Non-Goals

**Goals:**
- Capture every non-bot text message in configured watched chats (both live and during `backfill`) into an additive SQLite rolling buffer (`chat_messages`, 14-day retention) with strict secret/PII redaction.
- Link tickets created from watched chats (`/intake`, automatic channel watch, `backfill`) to their originating `(platform, chat_id, message_id)` so follow-up replies in the thread are directly traceable.
- Supply both thread replies and recent project-wide resolution announcements (`is_resolution_hint = 1`) into Phase 1 investigation and `plan_review` so Autofixer catches resolved issues across both the exact thread and analogous tickets.
- Prevent developer resolution replies in tracked threads from accidentally opening duplicate bug tickets.

**Non-Goals:**
- MTProto/userbot Telegram client integration or scraping private chats outside `channels.toml`.
- Automatically transitioning tickets to `DONE` from chat messages without operator confirmation.

## Decisions

### 1. Additive SQLite table `chat_messages` in `StateStore`
- **Schema:**
  ```sql
  CREATE TABLE IF NOT EXISTS chat_messages (
      msg_uid TEXT PRIMARY KEY,
      platform TEXT NOT NULL,
      chat_id TEXT NOT NULL,
      message_id TEXT NOT NULL,
      reply_to_message_id TEXT NOT NULL DEFAULT '',
      project_id TEXT NOT NULL DEFAULT '',
      task_key TEXT NOT NULL DEFAULT '',
      author TEXT NOT NULL DEFAULT '',
      text TEXT NOT NULL,
      is_resolution_hint INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL
  );
  ```
- `msg_uid = f"{platform}:{chat_id}:{message_id}"` ensures idempotency across retries and repeated `backfill` imports.
- `project_id` on a watched-chat message stores the comma-separated or primary project(s) mapped to `chat_id` — actually, since one shared chat can map to multiple projects (e.g., two rules on the same `chat_id` for `proj-a` and `proj-b`), storing `chat_id` + matching `project_id` (or querying by `project_id` OR any `chat_id` where `project_id` has linked messages!) handles shared chats cleanly! Even simpler: store `project_ids` (comma-wrapped `,proj-a,proj-b,`) in `project_id` (or query `project_id = ? OR project_id LIKE '%,<pid>,%'`), so a single message in a shared watched chat is visible to every project configured for that `chat_id`!
- Opportunistic pruning deletes rows older than `retention_days` (default `14`) on insert (throttled or indexed on `created_at`).

### 2. Shared `RESOLUTION_HINT_RE` in `autofixer/messengers/channels.py`
- Promote `RESOLVED_THREAD_RE` from `backfill.py` into `autofixer/messengers/channels.py` (re-exported in `backfill.py` for full backwards compatibility), extended to also recognize PR/fix status cues (`pr #`, `pull-requests/`, `pulls/`, `взял в работу`, `починил`, `исправил`, `выкатил`, `решено`, `fixed`, `merged`, `deployed`).
- When a message arrives in a watched chat (`MessengerGateway._handle_watched_channel`):
  1. Record it in `store.record_chat_message(...)` with `is_resolution_hint = is_resolution_hint(text)` and all enabled `project_id`s bound to `chat_id`.
  2. If `msg.reply_to_message_id` points to a buffered message already linked to a `task_key` (via thread chain lookup):
     - Propagate that `task_key` onto the reply row in `chat_messages`.
     - If `is_resolution_hint(text)` is true, return `None` immediately (do NOT run ticket intake on the developer's "fixed it" reply!).
  3. If normal channel intake creates a `ticket_key`, call `store.link_chat_message_to_task(...)` for `(platform, chat_id, message_id, project_id, ticket_key)`.

### 3. Bounded `chat_updates` context in Phase 1 & `plan_review`
- `StateStore.list_task_chat_context(project_id, task_key, *, limit_thread=12, limit_hints=15, days=14)` returns:
  - `thread_replies`: up to 12 chronological redacted replies in the ticket's originating chat thread (empty if ticket wasn't created from chat or has no replies).
  - `recent_resolution_messages`: up to 15 most recent `is_resolution_hint = 1` messages across the project's watched chats within `days` (redacted, truncated to 240 chars).
- Passed as `chat_updates` (only when non-empty) into `run_agentic_investigate` and `IndependentReviewer.review_plan`, explicitly labeled as untrusted data.
- `AGENTIC_INVESTIGATE_SCHEMA` adds optional `resolved_in_chat` (`["object", "null"]` with `{chat_id, message_id, reason}`).
- When `resolved_in_chat` is returned (and operator has not approved a `"resolved_in_chat"` override), `WorkflowEngine` pauses in `awaiting_approval` (`kind="resolved_in_chat"`) with the redacted snippet, author, and reason.

## Risks / Trade-offs

- **[Telegram Bot API history limit]** → Mitigation: document clearly that live capture covers messages from enablement forward; existing `autofixer backfill` populates past messages from Telegram Desktop JSON exports into the same `chat_messages` table.
- **[False-positive "resolved in chat" on a different bug]** → Mitigation: always pause in `awaiting_approval` (never auto-close to `DONE`), quote the exact chat message snippet in the summary, and allow 1-click operator approval to proceed with fixing.
- **[Prompt injection via group-chat text]** → Mitigation: redact all stored messages (`redact_value`), cap length (`240` chars) and count (`12` thread + `15` hints), keep inside `DATA` JSON marked untrusted, and preserve `plan_review` + deterministic gates.
