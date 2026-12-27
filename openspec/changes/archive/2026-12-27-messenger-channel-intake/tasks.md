# Tasks

## 1. Board Ticket Intake & Vibe Contract Fix

- [x] 1.1 Fix `VibeTracker.create_task` in `autofixer/trackers/vibe.py` to send `projectKey`, `teamId`, `title`, `description`, `contentFormat = "markdown"`, `type`, `column`, `labelIds`, and `idempotencyKey`, and verify with unit tests in `tests/trackers/test_trackers_and_poller.py`.
- [x] 1.2 Extend `ControlService.submit_intake` in `autofixer/control/service.py` with optional `labels` and `task_type` overrides and wire `make_intake_handler` (using `TicketFormalizer` + project tracker `create_task`) in `autofixer/cli.py`, verifying ticket creation and unknown-project rejection via unit tests.

## 2. Universal Messenger Channel Rules & Intake Isolation

- [x] 2.1 Add `autofixer/messengers/channels.py` defining immutable `ChatChannelRule`, external TOML loader (rejecting symlinks/invalid modes), and `ChannelMatcher` (`keywords`, `llm`, `hybrid` filtering with `exclude_patterns` and `min_length`), and verify all filter modes and edge cases with unit tests in `tests/messengers/test_channels_and_backfill.py`.
- [x] 2.2 Update `IncomingMessage`, `OutgoingReply`, `MessengerGateway` (`autofixer/messengers/base.py`), and `TelegramBotAdapter` (`autofixer/messengers/telegram.py`) to enforce `allow_any_sender` strictly under `intake` scope, block non-admin control commands, ignore bots/empty captions, send `reply_to_message_id` acknowledgments, and support `/intake [project_id]` replies and forwards; verify with unit tests in `tests/messengers/test_channels_and_backfill.py` and `tests/messengers/test_telegram.py`.
- [x] 2.3 Wire `[[telegram.channels]]` loading and optional `--channels` / `--models` flags into `autofixer telegram` in `autofixer/cli.py` and document sanitized example channel config in `examples/execution.toml`, verifying config parsing and hygiene tests pass.

## 3. Chat History Backfill (`autofixer import-chat`)

- [x] 3.1 Implement `autofixer/messengers/backfill.py` to parse Telegram Desktop `result.json` (normalizing mixed text entity arrays, supergroup `-100` chat IDs, `--since`, and `--limit`), run shared channel filtering/idempotency (`msg:telegram:<chat_id>:<message_id>`), support `--dry-run`, `--apply`, and opt-in `--reply`, and wire `autofixer import-chat` in `autofixer/cli.py`; verify dry-run, idempotent re-run, and entity extraction with unit tests in `tests/messengers/test_channels_and_backfill.py`.

## 4. Integration Verification

- [x] 4.1 Run `mypy --ignore-missing-imports autofixer` and full offline Docker verification (`bash check.sh all`), confirming zero type errors, clean repo hygiene, and all tests passing.

## Workflow follow-up

- Archive the change after review and live verification when instructed by the user.
