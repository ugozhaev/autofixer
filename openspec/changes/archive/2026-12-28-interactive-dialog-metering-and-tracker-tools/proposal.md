# Proposal: Interactive Dialog Cost Metering and Tracker Bridge Tools

## Why

Interactive agent terminals embedded in the Herdr dialog window run local coding CLIs (`claude`, `codex`, `agy`, `opencode`) directly through `herdr-core` without going through Autofixer's LLM router or tracker adapters. As a result, tokens and USD spent during interactive debugging or testing are missing from task totals, project budgets, and the Costs analytics tab, and interactive agents cannot reliably read, comment on, update, or requeue board tickets through Autofixer's tracker session (for example when a CLI's own MCP client fails auth or lacks tracker configuration).

## What Changes

- **Interactive dialog session registry & incremental usage metering:**
  - Persist interactive dialog sessions (`dialog_sessions` table in `StateStore`) linked to `(project_id, task_key?, agent_key, workspace_root, terminal_id)` with high-water marks for idempotent delta ingestion.
  - Add a modular local log reader (`autofixer/control/dialog_usage.py`) that incrementally reads per-step token/model/cost records from supported local agent session logs (`agy`, `claude`, `codex`, `opencode`), resolves USD cost via `ModelCatalog` pricing when not provided directly, and records deltas into `BudgetManager.record_usage(..., stage="interactive_dialog", tier="interactive")` under `run_id = "dialog:<session_id>"`.
  - Expose `POST /api/v1/dialog-sessions` (`control` scope, idempotent), `GET /api/v1/dialog-sessions` (`read` scope), `POST /api/v1/dialog-sessions/{session_id}/sync` (`control` scope), and `POST /api/v1/dialog-sessions/{session_id}/close` (`control` scope), plus periodic background sync in `autofixer-control` while active sessions exist.
  - Attribute interactive dialog spend to the exact `task_key` (or `"(project dialog)"` for project-scoped sessions) in `GET /api/v1/costs`, `GET /api/v1/tasks`, and `GET /api/v1/tasks/{project_id}/{task_key}` (also surfacing `dialog_cost_usd` / `dialog_tokens` alongside pipeline totals).
- **Tracker-agnostic read/write bridge for interactive agents (Vibe, GitHub, Forgejo, etc.):**
  - Extend `VibeTracker` (and `InMemoryTracker`) with description update support (`update_description` / `update_task` fields) while keeping `TrackerAdapter` backwards-compatible for adapters without description editing.
  - Expose tracker bridge endpoints on Control API using the project's configured tracker adapter:
    - `GET /api/v1/projects/{project_id}/tracker/tasks` (`read` scope)
    - `GET /api/v1/tasks/{project_id}/{task_key}/tracker` (`read` scope)
    - `POST /api/v1/tasks/{project_id}/{task_key}/tracker/comment` (`control` scope, idempotent) — posts to tracker and records in `dialog_messages`
    - `POST /api/v1/tasks/{project_id}/{task_key}/tracker/update` (`control` scope, idempotent) — updates description (replace or append), optionally transitions column and requeues in Autofixer, and syncs live `board_status`
    - `POST /api/v1/projects/{project_id}/tracker/tasks` (`control` scope, idempotent) — creates a new ticket on the project board
  - Expose the same tracker bridge tools in `autofixer/control/mcp.py` (`autofixer_list_tracker_tasks`, `autofixer_get_tracker_task`, `autofixer_post_tracker_comment`, `autofixer_update_tracker_task`, `autofixer_create_tracker_task`) and add a lightweight CLI subcommand (`autofixer dialog-tracker ...`) that authenticates via local control token env/file without embedding secrets in prompts.
- **Herdr dialog integration:**
  - Register a `dialog_session` when opening or switching an interactive agent terminal, pass `[autofixer-session:<session_id>]` (and `--session-id <uuid>` for Claude) plus `AUTOFIXER_URL`, `AUTOFIXER_PROJECT_ID`, `AUTOFIXER_TASK_KEY`, `AUTOFIXER_SESSION_ID` env vars and concise tracker CLI instructions in the context prompt.
  - Show live session spend (`$0.xx · Nk tok`) in the dialog window top bar and trigger final sync on close/kill.

## Capabilities

### New Capabilities

(None — extends existing `control-api-and-interfaces` capability.)

### Modified Capabilities

- `control-api-and-interfaces`: Add interactive dialog session metering (`dialog_sessions`, incremental agent log ingestion into `budget_usage`, task/cost attribution) and tracker-agnostic dialog bridge endpoints, MCP tools, and CLI helpers.

## Impact

- **Backend:** `autofixer/observability/store.py`, `autofixer/control/dialog_usage.py` (new), `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/control/mcp.py`, `autofixer/cli.py`, `autofixer/trackers/vibe.py`, `autofixer/trackers/base.py`.
- **Clients:** `clients/herdr-mod/main.js` (and synced live copy).
- **Security:** Secrets/PII remain rejected/redacted on all tracker writes and dialog messages; no tokens are placed in agent prompts; target repos and `autofixer-candidate` container remain strictly isolated; open-source repo stays free of internal URLs/credentials.
- **Out of scope / Deferred:** Intercepting arbitrary shell commands typed in plain `Shell` mode that bypass known CLI logs; mutating external agent MCP config files on the host automatically.
