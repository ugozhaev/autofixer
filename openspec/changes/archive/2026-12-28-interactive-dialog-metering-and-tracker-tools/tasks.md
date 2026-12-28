# Tasks: Interactive Dialog Cost Metering and Tracker Bridge Tools

## 1. Echelon 1 — Dialog Session Storage & Incremental Usage Metering

- [x] 1.1 Add `dialog_sessions` table, migration, CRUD helpers, and `get_cost_analytics` join for `dialog:<session_id>` attribution in `autofixer/observability/store.py`; verify SQLite migration and cost attribution with unit tests in `tests/core/test_lease_and_budgets.py`.
- [x] 1.2 Implement `autofixer/control/dialog_usage.py` with pluggable incremental log parsers (`agy`, `claude`, `codex`, `opencode`) and `ModelCatalog` + fallback pricing resolution; verify deterministic matching, zero double-counting across repeated syncs, and unknown-model fallback with fixture-based unit tests in `tests/control/test_dialog_usage.py`.
- [x] 1.3 Wire `register_dialog_session`, `list_dialog_sessions`, `sync_dialog_session`, `sync_active_dialog_sessions`, and `close_dialog_session` in `autofixer/control/service.py`, add task-level `dialog_cost_usd`/`dialog_tokens` rollups to `list_tasks` and `get_task_detail`, expose `/api/v1/dialog-sessions*` routes and background sync thread in `autofixer/control/http.py` and `autofixer/cli.py`, and verify scope enforcement, idempotency, and cost rollups in `tests/control/test_control_api.py`.

## 2. Echelon 2 — Tracker-Agnostic Bridge (Service, HTTP, MCP, CLI)

- [x] 2.1 Add `update_task(task, *, description=None, column=None, idempotency_key)` to `autofixer/trackers/vibe.py` and `InMemoryTracker` in `autofixer/trackers/base.py`, preserving optimistic locking (`expectedVersion`) and idempotency; verify description replace/append and conflict handling in `tests/trackers/test_trackers_and_poller.py`.
- [x] 2.2 Add tracker bridge methods (`list_tracker_tasks`, `get_tracker_task`, `post_tracker_comment`, `update_tracker_task`, `create_tracker_task`) with secret rejection, PII redaction, quarantine release/requeue, and live `board_status` + `dialog_messages` sync in `autofixer/control/service.py`, expose `/api/v1/projects/{id}/tracker/tasks` and `/api/v1/tasks/{id}/{key}/tracker*` routes in `autofixer/control/http.py`, and verify all scopes, sanitization, and sync behavior in `tests/control/test_control_api.py`.
- [x] 2.3 Expose the 5 tracker bridge tools in `autofixer/control/mcp.py` and add the `autofixer dialog-tracker` CLI subcommand (`show`, `list`, `comment`, `update`, `create`) in `autofixer/cli.py` reading local control env without secrets in prompts; verify MCP schemas/scopes and CLI command behavior in `tests/control/test_web_and_mcp.py`.

## 3. Echelon 3 — Herdr Dialog Integration & Full Verification

- [x] 3.1 Update `clients/herdr-mod/main.js` (and sync to `/home/user/.config/herdr-app/mods/autofixer-panel/main.js`) to register `dialog_sessions` before spawning terminals, pass session markers (`--session-id` for Claude) + `AUTOFIXER_*` env vars + concise `autofixer dialog-tracker` usage hint in context, show live session spend in the dialog top bar, and trigger final sync on close/stop; verify with `herdr-app check` and `herdr-app status`.
- [x] 3.2 Run full verification (`bash check.sh all`, `mypy`, `herdr-app check`, live `autofixer-control` smoke test) and confirm `tests/test_repo_hygiene.py` and all unit tests pass.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive interactive-dialog-metering-and-tracker-tools --yes` after verification passes and update `STATE.md`.
