# Proposal

## Why

Teams receive bug reports and operational requests in shared messenger group chats from multiple participants, not only from bot administrators. Currently `autofixer` restricts Telegram handling to administrator `user_id`s, does not wire `ControlService.intake_handler` to create real board tickets in the CLI, has a schema mismatch in `VibeTracker.create_task`, and provides no way to backfill pre-existing messages sent before a bot joined a group chat.

## What Changes

- Add external, project-agnostic messenger channel watch rules (`[[telegram.channels]]` in `execution.toml` or a dedicated `--channels` TOML) supporting per-chat topic filtering (deterministic keyword/regex patterns and optional LLM relevance classification), multi-rule routing per chat, configurable `reply_to_message_id` acknowledgments, and anti-noise guardrails (ignore bots, empty/short messages, duplicates).
- Enforce strict privilege separation on watched channels: `allow_any_sender = true` grants `intake`-only scope for matched channel rules, while all control commands (`/pause`, `/resume`, `/approve`, `/reject`, `/status`, `/task`) remain strictly restricted to authorized operator `user_id`s.
- Wire `ControlService.intake_handler` in `autofixer/cli.py` so both channel `mode = "ticket"` intake and `/task` formalize sanitized messages via `TicketFormalizer` and create tickets with configured labels and task type on the target project's board (`Vibe`, `GitHub Issues`, `Forgejo Issues`).
- Align `VibeTracker.create_task` with the real Vibe MCP contract (`teamId`, `labelIds`, `idempotencyKey`, `contentFormat = "markdown"`).
- Add two backlog-capture paths sharing the same filter/formalizer/idempotency pipeline (`msg:<platform>:<chat_id>:<message_id>`):
  - `autofixer import-chat` CLI for Telegram Desktop JSON history exports (`result.json`) with `--since`, `--limit`, `--dry-run`, `--apply`, and opt-in `--reply`.
  - In-chat targeted capture via `/intake` reply to an older message or forwarded message from an authorized operator.

## Capabilities

### New Capabilities
- `messenger-channels`: External watch rules for shared group chats with intake-only sender isolation, deterministic/LLM topic filtering, reply acknowledgments, and targeted `/intake` reply capture.
- `chat-history-backfill`: Offline history import (`autofixer import-chat`) for Telegram Desktop JSON exports reusing channel filter rules, dry-run preview, idempotent deduplication, and opt-in reply acknowledgment.
- `board-ticket-intake`: End-to-end ticket creation from messenger intake through `ControlService.intake_handler`, `TicketFormalizer`, and board adapters including the corrected `VibeTracker.create_task` contract.

### Modified Capabilities

## Impact

- Affected modules: `autofixer/messengers/base.py`, `autofixer/messengers/telegram.py`, `autofixer/messengers/channels.py` (new), `autofixer/messengers/backfill.py` (new), `autofixer/trackers/vibe.py`, `autofixer/trackers/base.py`, `autofixer/control/service.py`, `autofixer/cli.py`, `examples/execution.toml`.
- Zero new runtime dependencies (Python stdlib only); all verification runs inside Docker via `bash check.sh all`.
- Deferred / out of scope: Userbot/MTProto session-based Telegram history scraping (avoided to prevent personal account credential exposure); live external chat rules stay strictly outside the repository under `~/.config/autofixer/`.
