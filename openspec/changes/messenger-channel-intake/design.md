# Design

## Context

See `proposal.md` for motivation. Currently `autofixer/messengers/base.py` rejects any sender not in `allowed_user_ids`, `autofixer/cli.py` instantiates `ControlService` without an `intake_handler`, and `autofixer/trackers/vibe.py` sends `labels` without `teamId` or `idempotencyKey` in `create_task()`. Telegram Bot API provides no `getHistory` method for messages posted before a bot joined a group.

## Goals / Non-Goals

**Goals:**
- Universal, externally configured group-chat watch rules with strict `intake`-only isolation for non-admin senders.
- Single shared intake/filter/dedup pipeline serving live Telegram updates, `/intake` reply capture, and offline Telegram Desktop JSON export backfill (`autofixer import-chat`).
- Real end-to-end ticket creation from `ControlService.submit_intake` across Vibe, GitHub Issues, and Forgejo Issues with schema-compliant `VibeTracker.create_task`.

**Non-Goals:**
- MTProto / personal userbot scraping.
- Hardcoding any project-specific chat IDs, topics, or keywords inside `/home/user/dev/autofixer`.
- Changing two-container execution or candidate verification isolation.

## Decisions

### 1. External Channel Rule Schema (`autofixer/messengers/channels.py`)
Define immutable `ChatChannelRule` loaded from `[[telegram.channels]]` in `execution.toml` (or an external `--channels` TOML file verified not to be a symlink):
```toml
[[telegram.channels]]
id = "support-service-a"
chat_id = "-1001234567890"
enabled = true
allow_any_sender = true
project_id = "service-a"
mode = "ticket"              # "inbox" | "ticket"
labels = ["autofix", "support"]
task_type = "Bug"
filter_mode = "hybrid"       # "keywords" | "llm" | "hybrid"
include_patterns = ["..."]
exclude_patterns = ["..."]
topic_description = "..."
confidence_threshold = 0.75
min_length = 12
reply_to_message = true
reply_template = "Принято в работу ({ref})."
```
- **Alternative considered:** Putting chat IDs inside each `profiles/*.toml`. Rejected because one shared chat often serves multiple projects and operators manage bot/channel credentials alongside `execution.toml`.

### 2. Privilege Separation & Filter Pipeline
- `IncomingMessage` gains `is_bot: bool = False`, `sender_name: str = ""`, `reply_to_text: str = ""`, `reply_to_message_id: str = ""`, `forwarded: bool = False`.
- `TelegramBotAdapter.process_update` reads `text` or `caption`, `from.is_bot`, `reply_to_message`, and `forward_origin`/`forward_from`, and returns/sends a structured `OutgoingReply(text, reply_to_message_id)`.
- In `MessengerGateway.handle()`:
  - If `msg.is_bot`: return `None`.
  - Admin commands (`/start`, `/help`, `/status`, `/pause`, `/resume`, `/approve`, `/reject`, `/idea`, `/task`, `/chatid`, `/intake`) require `msg.user_id in allowed_user_ids`.
  - For non-command messages in a chat matching configured `ChatChannelRule`s: check `allow_any_sender` (or admin), enforce `min_length`, run `ChannelFilter` (`keywords` regex/substring check -> optional triage-tier LLM relevance check with strict JSON schema & context hash), and invoke `service.submit_intake` with `AuthContext(actor=f"telegram:{msg.user_id}", scope="intake")`.
  - Idempotency key: `msg:telegram:{chat_id}:{message_id}` (or original `reply_to_message_id` for `/intake` reply).

### 3. ControlService Intake Handler & Vibe `create_task` Fix
- Add `labels: tuple[str, ...] = ()` and `task_type: str = ""` optional parameters to `ControlService.submit_intake` and `intake_handler`.
- Build a reusable `make_intake_handler(profiles, trackers, formalizer)` in `autofixer/cli.py` wired into `control`, `telegram`, `mcp`, and `import-chat` commands.
- Update `VibeTracker.create_task` to pass `projectKey`, `teamId` (if configured), `title`, `description`, `contentFormat: "markdown"`, `type`, `column`, `labelIds`, and `idempotencyKey` (generated UUID or caller-provided key).

### 4. Offline Backfill (`autofixer/messengers/backfill.py`)
- Parse Telegram Desktop `result.json` (`id`, `messages[]`). For supergroups, normalize numeric export `id` to Bot API `chat_id` (`-100{id}` when `type` is `private_supergroup`/`public_supergroup`/`private_channel`/`public_channel`, or allow `--chat-id` override).
- Extract plain text from string or list of text entities; filter by `type == "message"`, non-empty text, `--since` ISO timestamp, and `--limit`.
- Reuse `ChannelMatcher` and `ControlService.submit_intake` so deduplication (`idempotency_keys` table) guarantees safe re-runs and zero overlap with live bot messages.

## Risks / Trade-offs

- **[LLM filter false positives in noisy group chats]** → Default `hybrid` mode requires keyword/regex match OR high-confidence LLM verdict (`>= 0.75`), with `exclude_patterns` and `min_length` guardrails; operators can start with `keywords` or `mode = "inbox"` / `--dry-run`.
- **[Telegram Desktop export chat ID prefix differences]** → Support explicit `--chat-id` / `--channel` matching so supergroup `-100` prefix mismatches cannot fail silently.
- **[Vibe label rejection for non-existent label names]** → Return sanitized error in logs without crashing the polling loop; document pre-creating custom labels in Vibe UI.
