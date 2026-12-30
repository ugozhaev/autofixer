# Design: Internal Queue and Simple External Boards

## Architecture Overview

```text
Inbound sources (Telegram, UI, manual)
    -> External boards (0..N per project: Vibe, GitHub, Forgejo)  [TODO / open + assignee]
    -> Sync layer -> SQLite internal_tasks (sole execution queue & 9 canonical stages)
    -> Worker + Engine + Reviewer (project-scoped workspace, instructions, skills, MCP)
    -> Repository PRs (human-readable explanations in PR description, commits, code comments)
    -> External board sink: ONLY PR link comment (when PR exists) + DONE/closed (when merged)
```

## Key Data & Contract Decisions

1. **`internal_tasks` table (`autofixer/observability/store.py`):**
   - Primary key `(board_id, task_key)`.
   - Stores `project_id`, `stage` (one of the 9 canonical stages), `title`, `description`, `ticket_url`, `task_type`, `work_type`, `labels_json`, `sprint_id`, `team`, `assignee`, `board_status`, `external_version`, `created_at`, `updated_at`, `synced_at`.
   - `sync_external_task(...)`: inserts unseen external tasks as `stage = "unlabeled"` (or seeds from the latest historical `runs` row if already processed before migration); for existing rows updates metadata/version/board_status without resetting `stage` unless the external board reports terminal close (`done`).
   - `set_internal_task_stage(board_id, task_key, stage, ...)`: atomic stage transition used by worker, engine, supervisor, and operator requeue (`ready`).
   - `list_runnable_internal_tasks(board_id=None)`: returns rows with `stage IN ('unlabeled', 'ready')` for worker execution.
   - `create_local_task(project_id, title, description, ...)`: creates a `LOCAL-<n>` task under `board_id = f"local-{project_id}"` for board-less projects.

2. **Tracker adapters (`autofixer/trackers/`):**
   - `LocalTracker`: thin adapter backed by `StateStore` (`internal_tasks`) for `type = "local"` projects.
   - `VibeTracker`:
     - `list_pending()` queries `columnCategory: ["TODO"]` + `sort: "createdDesc"` + `assigneeId` (plus optional `teamId` when configured). No column-name assumptions.
     - `create_task()` targets `config.create_team or config.team or _resolve_create_team()`.
     - `resolve_done_column(team)` resolves the team's `category == "DONE"` column (fallback `config.done` / `"DONE"`).
   - `GitHubIssuesTracker` & `ForgejoIssuesTracker`:
     - `_resolve_assignee()` resolves `"me"` via `GET /user` / `GET /api/v1/user` and caches the login; explicit usernames pass through unchanged.
   - `MultiBoardPoller.claim_with_lease()`: acquires the exclusive local lease and verifies the task is still open/not closed on the board without mutating external columns or labels.

3. **Zero external noise (`autofixer/workflows/engine.py`, `autofixer/cli.py`, `autofixer/workflows/supervisor.py`):**
   - `engine._sync_stage()` updates `internal_tasks.stage` only.
   - `engine._apply_triage()` updates `internal_tasks` / `runs` metadata only; never calls `tracker.update_task()` on external boards.
   - `_apply_outcome_to_board()`:
     - When `outcome.pr_urls` is non-empty: posts a concise PR-link comment (`PR:\n- <alias>: <url>`).
     - When `outcome.status in ("merged", "done", "already_done", "obsolete")`: transitions external ticket to `DONE` / `closed`.
     - When `outcome.status in ("deferred", "feature")` or failed / `needs_attention` / `paused` / `awaiting_approval`: performs zero external writes.
   - `supervisor`: crash recovery and PR-conflict requeue update `internal_tasks.stage` (`ready` / `needs_attention`) without posting crash comments or moving intermediate columns on external boards; merged PR reconciliation transitions external tickets to `DONE` / `closed` and updates `internal_tasks.stage = "done"`.

4. **Profiles & Project Context (`autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/workflows/stages.py`):**
   - `TrackerConfig.create_team: str = ""`
   - `ProjectProfile.trackers: tuple[TrackerConfig, ...] = ()` (always includes primary `tracker`; supports `[[trackers]]` in TOML and omitted `[tracker]` / `type = "local"`).
   - `ProjectProfile.instructions: tuple[str, ...] = ()` and `ProjectProfile.skills: tuple[str, ...] = ()`.
   - `stages._format_edit_prompt()` injects bounded, redacted excerpts of configured project instructions/skills plus discovered repo `AGENTS.md`/`CLAUDE.md` files for the active project.
