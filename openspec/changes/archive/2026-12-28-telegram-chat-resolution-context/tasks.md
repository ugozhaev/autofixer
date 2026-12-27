# Tasks

## 1. Echelon 1: SQLite Watched-Chat Buffer & Live/Backfill Ingestion

- [x] 1.1 Add additive `chat_messages` table plus `record_chat_message`, `link_chat_message_to_task`, and `list_task_chat_context` (with redaction, thread-chain reply lookup, shared-chat project matching, and 14-day pruning) in `autofixer/observability/store.py`; verify with unit tests in `tests/messengers/test_channels_and_backfill.py` in Docker.
- [x] 1.2 Move/share `RESOLVED_THREAD_RE` + `is_resolution_hint` helper in `autofixer/messengers/channels.py`, record all non-bot watched-chat messages and ticket links in `autofixer/messengers/base.py` (suppressing resolution replies in tracked threads from spawning duplicate tickets), and populate `chat_messages` + ticket links in `autofixer/messengers/backfill.py`; verify live ingestion, thread reply suppression, redaction, and backfill buffering in `tests/messengers/test_channels_and_backfill.py`.

## 2. Echelon 2: Investigation, Plan Review, and Engine Integration

- [x] 2.1 Extend `AGENTIC_INVESTIGATE_SCHEMA`, `run_agentic_investigate` (`autofixer/workflows/stages.py`), and `IndependentReviewer.review_plan` (`autofixer/workflows/reviewer.py`) to accept optional redacted `chat_updates` (`thread_replies` + `recent_resolution_messages`) and emit optional `resolved_in_chat`; verify schema and context passing in `tests/workflows/test_bugfix_engine.py`.
- [x] 2.2 Wire `list_task_chat_context` and `resolved_in_chat` early pause (`awaiting_approval`, `kind="resolved_in_chat"`, operator override support) in `WorkflowEngine` (`autofixer/workflows/engine.py`); verify pause with quoted redacted snippet and operator approval override in `tests/workflows/test_bugfix_engine.py`.

## 3. Echelon 3: Full Verification

- [x] 3.1 Run full Docker verification (`bash check.sh all`) and `mypy` on all modified files, ensuring repo hygiene and all tests pass green.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive telegram-chat-resolution-context --yes` once verification passes.
