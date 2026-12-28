# Design: Interactive Dialog Cost Metering and Tracker Bridge Tools

## Context

See `proposal.md` for motivation. Currently:
- The Herdr mod (`clients/herdr-mod/main.js`) embeds a live `herdr-core` terminal (`agy`, `claude`, `codex`, `opencode`, `shell`) directly inside a floating dialog window for a project or task.
- `budget_usage` in `StateStore` (`autofixer/observability/store.py`) already stores `model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens`, `tokens`, and `cost_usd`, joined with `runs` inside `get_cost_analytics()`.
- Direct local measurements on host CLI session logs confirmed exact per-step token/model telemetry on disk for all four CLIs:
  - **Antigravity (`agy`):** `~/.gemini/antigravity-cli/brain/<conv_id>/.system_generated/logs/transcript.jsonl` (`step_index=0` `USER_INPUT` carries the session marker; `PLANNER_RESPONSE` steps contain `model`, `input_tokens`, `cache_read_tokens`, `output_tokens`).
  - **Claude Code (`claude`):** `~/.claude/projects/<encoded_cwd>/<session_id>.jsonl` (supports explicit `--session-id <uuid>`; assistant rows contain `message.model`, `message.usage.{input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens}`).
  - **Codex (`codex`):** `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (prompt contains session marker; `token_usage_record` events carry unique `response_id`, `model`, `usage.{input_tokens, cached_input_tokens, output_tokens, total_tokens}`).
  - **OpenCode (`opencode`):** `~/.local/share/opencode/opencode.db` (`session` & `message` tables with `tokens_input`, `tokens_output`, `tokens_reasoning`, `tokens_cache_read`, `tokens_cache_write`, `cost`, `model`, `directory`, `time_created`).
- Host `agy` MCP logs also showed its direct HTTP MCP connection to Vibe dropping on `notifications/roots/list_changed` (`Unauthorized`), whereas Autofixer's own `VibeTracker` (`autofixer/trackers/vibe.py`) already maintains a clean handshake/re-auth session and supports `list_tasks`, `get_task`, `save_task_comment`, `update_task`, and `create_task`.

## Goals / Non-Goals

**Goals:**
- Meter interactive dialog terminal spend accurately and idempotently into `budget_usage`, `GET /api/v1/costs`, and task/project totals without modifying or breaking native interactive CLI TUIs.
- Give every interactive dialog agent (`agy`, `claude`, `codex`, `opencode`, `shell`) reliable, sanitized, tracker-agnostic read/write access to the project's board via Autofixer Control API, MCP, and a zero-secret-in-prompt CLI helper (`autofixer dialog-tracker`).
- Keep `autofixer` core 100% open-source, tracker-agnostic, and free of internal URLs/credentials.

**Non-Goals:**
- Rewriting or patching external agent CLI binaries or mutating user-owned `~/.gemini/` / `~/.codex/` / `~/.claude.json` config files automatically.
- Intercepting or proxying HTTPS LLM traffic (too brittle across OAuth/gRPC/local CLIs; local log ingestion is non-invasive and zero-overhead).
- Metering arbitrary commands run inside a plain `Shell` session that do not invoke a supported agent CLI.

## Decisions

### 1. Storage Schema (`StateStore` in `autofixer/observability/store.py`)
Add table `dialog_sessions`:
```sql
CREATE TABLE IF NOT EXISTS dialog_sessions (
    session_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_key TEXT NOT NULL DEFAULT '',
    agent_key TEXT NOT NULL,
    workspace_root TEXT NOT NULL DEFAULT '',
    terminal_id TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    total_tokens INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    last_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    started_at TEXT NOT NULL,
    last_synced_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_dialog_sessions_scope ON dialog_sessions(project_id, task_key, status);
```
- **Attribution in `budget_usage`:** Interactive usage deltas are written via `BudgetManager.record_usage(project_id, f"dialog:{session_id}", delta_tokens, delta_cost, model=model, provider=agent_key, tier="interactive", stage="interactive_dialog", input_tokens=delta_in, output_tokens=delta_out)`.
- **Attribution in `get_cost_analytics()`:** Left-join `dialog_sessions ds ON ('dialog:' || ds.session_id) = b.run_id`. Resolve `task_key` as `r.task_key` (pipeline run) -> `ds.task_key` (task dialog) -> `"(project dialog)"` (project dialog where `ds.session_id IS NOT NULL`) -> `"(system/other)"`.
- **Attribution in `list_tasks()` and `get_task_detail()`:** Sum `dialog_sessions` grouped by `(project_id, task_key)` and add to `total_cost_usd` and `total_tokens`, while also returning `dialog_cost_usd` and `dialog_tokens` explicitly so operators can distinguish pipeline vs interactive spend.
- *Alternative considered:* Mutating `runs.cost_usd` directly. Rejected because it blurs historical attempt receipts and fails when a task has not run in the pipeline yet.

### 2. Local Agent Log Ingestion (`autofixer/control/dialog_usage.py`)
Create a clean, testable module with pluggable per-agent readers accepting injectable base directories (`home: Path`) for unit testing:
- **Deterministic session matching:**
  - When registering a session (`POST /api/v1/dialog-sessions`), the API returns `session_id` (UUID-based) and `marker = f"[autofixer-session:{session_id}]"`.
  - Herdr embeds `marker` in the initial context prompt (and passes `--session-id <uuid>` to `claude`).
  - Once matched to a concrete `log_path` (or OpenCode `session.id`), `log_path` is persisted on `dialog_sessions` so subsequent syncs read it directly in O(1).
- **Idempotent delta tracking (`cursor_json`):**
  - `agy`: stores `{"last_step_index": int}`; only ingests `PLANNER_RESPONSE` steps with `step_index > last_step_index`.
  - `claude`: stores `{"seen_ids": [...], "byte_offset": int}`; reads appended JSONL lines and deduplicates by `requestId` / `message.id`.
  - `codex`: stores `{"seen_response_ids": [...], "byte_offset": int}`; reads appended JSONL lines and deduplicates `token_usage_record` by `response_id`.
  - `opencode`: stores `{"seen_message_ids": [...]}` or high-water `time_updated`; reads SQLite in read-only URI mode (`mode=ro`) to avoid lock interference.
- **Model pricing resolution:**
  - If the agent log reports a positive `cost` (e.g., OpenCode), use it directly.
  - Otherwise resolve `(cost_per_1k_input_usd, cost_per_1k_output_usd)` from `ModelCatalog` by exact model name, normalized prefix match (e.g. `claude-opus`, `gpt-6`, `gemini`), or a conservative built-in fallback table (treating cached input tokens at 0.1x input rate when split fields exist).
- **Sync cadence:**
  - Background polling thread inside `autofixer control` syncs `status = 'active'` sessions every 15s (best-effort, non-blocking).
  - Explicit `POST /api/v1/dialog-sessions/{session_id}/sync` and `POST /api/v1/dialog-sessions/{session_id}/close` (which performs a final sync before marking `closed`) are callable by Herdr on header refresh and on window close/stop.

### 3. Tracker-Agnostic Bridge (API + MCP + CLI)
- **Adapter extension (`autofixer/trackers/vibe.py` & `base.py`):**
  - Add `update_task(task, *, description=None, column=None, idempotency_key)` on `VibeTracker` and `InMemoryTracker` (sending `expectedVersion` and `contentFormat: "markdown"` to Vibe's `update_task` MCP tool). Adapters without `update_task` fall back cleanly to `transition()` for column changes and raise `ValueError("tracker does not support description updates")` if description edit is requested.
- **Service & HTTP endpoints (`autofixer/control/service.py`, `http.py`):**
  - `GET /api/v1/projects/{project_id}/tracker/tasks` (`read`): lists pending/sprint tasks via adapter (`limit`, optional `query` filter).
  - `GET /api/v1/tasks/{project_id}/{task_key}/tracker` (`read`): fetches live ticket (`title`, `description`, `status`, `labels`, `version`, `comments`, `url`) and refreshes `board_status` in `StateStore`.
  - `POST /api/v1/tasks/{project_id}/{task_key}/tracker/comment` (`control`, `Idempotency-Key`): rejects secrets, redacts PII, calls `adapter.post_comment(...)`, stores synced entry in `dialog_messages`.
  - `POST /api/v1/tasks/{project_id}/{task_key}/tracker/update` (`control`, `Idempotency-Key`): accepts `description` (replace), `append_description` (appends separated section to current live description), `column` (optional transition), and `requeue: bool` (releases quarantine and moves to `tracker.todo`); rejects secrets, redacts PII, updates `board_status`, records audit entry in `dialog_messages`.
  - `POST /api/v1/projects/{project_id}/tracker/tasks` (`control`, `Idempotency-Key`): accepts `title`, `description`, `task_type`, `labels`; sanitizes and creates ticket via `adapter.create_task(...)`.
- **MCP & CLI exposure (`autofixer/control/mcp.py`, `autofixer/cli.py`):**
  - Add 5 typed MCP tools (`autofixer_list_tracker_tasks`, `autofixer_get_tracker_task`, `autofixer_post_tracker_comment`, `autofixer_update_tracker_task`, `autofixer_create_tracker_task`) delegating directly to `ControlService`.
  - Add `autofixer dialog-tracker <show|list|comment|update|create>` CLI subcommand reading `AUTOFIXER_URL`, `AUTOFIXER_PROJECT_ID`, `AUTOFIXER_TASK_KEY`, and `~/.config/autofixer/control.env` (never accepting or printing secrets in prompts).
- **Herdr launcher integration (`clients/herdr-mod/main.js`):**
  - Before spawning a terminal, calls `POST /api/v1/dialog-sessions` to obtain `session_id` and `marker`.
  - Passes `AUTOFIXER_URL`, `AUTOFIXER_PROJECT_ID`, `AUTOFIXER_TASK_KEY`, `AUTOFIXER_SESSION_ID` into the spawned terminal's shell environment and includes the marker + a 4-line `autofixer dialog-tracker` cheat sheet in the initial context prompt.
  - Displays live session spend in `renderTermHeader` and calls `/close` on `Стоп` and `/sync` on refresh/close.

## Risks / Trade-offs

- **CLI log format drift** (upstream `agy`/`claude`/`codex`/`opencode` updates changing JSONL schema) → Keep each agent parser isolated in `dialog_usage.py`, fail soft with debug logging (never crash control API), and cover every parser with fixture unit tests.
- **Unpriced or unknown model names** → Resolve via `ModelCatalog` first, then conservative prefix table, and always record exact `tokens` even if `cost_usd == 0.0` (never drop token metrics).
- **Concurrent description edits in Vibe** → Always read fresh `get_task` before `append_description` and pass `expectedVersion` to Vibe's optimistic locking; surface HTTP `409` cleanly on conflict so the agent can retry.
- **Secret leakage through agent-driven tracker writes** → Reuse `contains_secrets` + `redact_text` at the `ControlService` ingress before any tracker call; keep control token in `~/.config/autofixer/control.env` (mode `0600`), never in prompt text.

## Migration Plan

- `StateStore._migrate()` creates `dialog_sessions` with `CREATE TABLE IF NOT EXISTS` automatically on startup; zero manual DB migration required.
- Existing `budget_usage`, `runs`, and `dialog_messages` rows remain untouched and fully compatible.
- Rollback: revert code; `dialog_sessions` table is inert if unused.
