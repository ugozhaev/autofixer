# Design

## Context

See `proposal.md` for motivation. Three systemic defects currently keep completed/obsolete tasks in active columns and cluttering the task feed:
1. `TrackerConfig` lacks a `done` column, so terminal outcomes (`already_done`, `obsolete`) fall into `rework`, while PR merges (both operator-triggered and supervisor-detected) never transition cards to `DONE`.
2. `GitHubIssuesTracker._to_task` and `ForgejoIssuesTracker._to_task` inspect only labels and ignore `issue["state"] == "closed"`, while `transition()` never PATCHes `state = "closed"`.
3. `SupervisorEngine.sweep()` scans older `published` runs even when the task's latest run is already terminal (`already_done`), overwriting `updated_at` and emitting a late `pr_merged` event after `already_done`.
4. `StateStore` does not persist `sprint_id` on runs or closed sprint records per board, so `ControlService.list_tasks()` cannot distinguish completed tasks from active vs. closed sprints.

## Goals / Non-Goals

**Goals:**
- Provide an explicit, validated `TrackerConfig.done` field with backwards-compatible defaults (`"DONE"` for Vibe/memory, `"closed"` for GitHub/Forgejo).
- Guarantee every terminal path (`already_done`, `obsolete`, operator merge, supervisor external merge) moves the board card to `done` via the durable outbound outbox (`safe_transition`).
- Fix GitHub/Forgejo closed-state reading and writing.
- Make supervisor PR-merge detection strictly latest-run-scoped so `pr_merged` never fires after a newer terminal state.
- Persist `runs.sprint_id` and `board_sprints` in SQLite (additive, zero-downtime migration) and hide `done` tasks from closed sprints in default `GET /api/v1/tasks`.

**Non-Goals:**
- Changing external operator profile files inside `~/.config/autofixer/` (defaults handle existing profiles cleanly; operators may optionally customize `tracker.done`).
- Auto-deleting historical rows from SQLite `runs` (costs/analytics and `include_archived=true` continue to read full history).
- Auto-closing `duplicate_of` sibling tasks directly to `DONE` without review (remains `review`).

## Decisions

### 1. Package & Contract Changes
- `autofixer/core/models.py`: Add `done: str = "DONE"` to `TrackerConfig`.
- `autofixer/core/profiles.py`: Parse optional `tracker.done` (default `"closed"` if `tracker_type in ("github", "forgejo")` else `"DONE"`). Reject empty string or overlap with `{todo, progress, review, rework, approval}`. Add `done` to `profile_json_schema()`.
- `autofixer/trackers/github_issues.py` & `autofixer/trackers/forgejo_issues.py`:
  - In `_to_task()`: if `str(issue.get("state") or "").strip().lower() == "closed"`, set `status = "closed"` before label matching.
  - In `transition(task, column, ...)`: if `column.strip().lower() in ("closed", "done", self.config.done.strip().lower())`, PATCH issue with `{"state": "closed", "labels": filtered_labels}` (stripping managed workflow labels); otherwise keep existing label-swap behavior (and ensure `state = "open"` if reopening from closed).
- `autofixer/trackers/vibe.py` & `autofixer/trackers/base.py`:
  - Add `list_sprints(statuses: tuple[str, ...] = ("active", "closed"), limit: int = 20) -> list[SprintInfo]` to `VibeTracker` (1 MCP `list_sprints` call) and `InMemoryTracker` (for deterministic tests).
- `autofixer/observability/store.py`:
  - Additive column migration: `ALTER TABLE runs ADD COLUMN sprint_id TEXT NOT NULL DEFAULT ''`.
  - New additive table:
    ```sql
    CREATE TABLE IF NOT EXISTS board_sprints (
        board_id TEXT NOT NULL,
        sprint_id TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        start_day TEXT NOT NULL DEFAULT '',
        end_day TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (board_id, sprint_id)
    );
    ```
  - Update `upsert_run(...)` and `sync_task_board_state(...)` to accept optional `sprint_id: str = ""` (preserving existing non-empty `sprint_id` when blank is passed).
  - Add `upsert_board_sprints(board_id: str, sprints: list[SprintInfo])` and `list_board_sprints(board_id: str | None = None) -> dict[str, list[dict[str, Any]]]`.
- `autofixer/cli.py`:
  - `_apply_outcome_to_board()`: route `outcome.status in ("already_done", "obsolete", "merged")` to `profile.tracker.done` (and sync `board_status` in `store` when delivered).
  - `merge_post_hook()`: transition the merged task to `profile.tracker.done` via `safe_transition` and immediately sync `board_status` in `store`.
  - `_run_poll_cycle()`: inside the existing 5-minute throttled sync block (`sync:board_state:last_ts`), pass `sprint_id=task_obj.sprint_id` into `sync_task_board_state(...)` and, for each healthy sprint-capable board (`adapter.capabilities.supports_sprints`), call `adapter.list_sprints(("active", "closed"))` once and persist into `board_sprints`.
- `autofixer/workflows/supervisor.py`:
  - In section 2b (post-PR merge & conflict watchdog), track `seen_tasks: set[tuple[str, str]]` for **every** `(project_id, task_key)` on its latest run first (since `list_runs` is ordered by `updated_at DESC`):
    - If the latest run is already terminal (`merged`, `already_done`, `obsolete`), mark `(pid, tk)` as seen so older `published` attempts are NEVER re-scanned or overwritten with late `pr_merged` events.
    - If the latest run is already terminal (`merged`, `already_done`, `obsolete`) AND its `board_status` is not yet terminal, reconcile the board transition to `prof.tracker.done` once (guarded by a runtime flag `supervisor:board_close:{pid}:{tk}`) via `safe_transition` without modifying the run's status or timestamp.
    - If the latest run is `published` and `all(c.already_merged for c in checks)`, mark it `merged`, emit `pr_merged`, and transition the ticket to `prof.tracker.done` via `safe_post_comment` + `safe_transition` + `sync_task_board_state`.
- `autofixer/control/service.py` & `autofixer/control/http.py`:
  - Add `"obsolete"` to `_DONE_STATUSES` and treat `prof.tracker.done.lower()` as terminal in `resolve_effective_task_state()`.
  - Add `include_archived: bool = False` to `ControlService.list_tasks(...)` and query param `include_archived` (`"1"` / `"true"`) on `GET /api/v1/tasks`.
  - Compute `_is_closed_sprint_done(item, board_sprints)` for `status_group == "done"`:
    - If `item["sprint_id"]` matches a sprint in `board_sprints[board_id]` with `status in ("closed", "completed")` → archived.
    - Else if `board_id` has sprints in `board_sprints` and `item["sprint_id"] == ""`: compare `item["updated_at"][:10]` against the active sprint's `start_day` (strictly `< start_day`) or latest closed sprint's `end_day` (`<= end_day`) → archived.
    - Never archive when `status_group != "done"`.
  - Exclude archived items by default before computing `status_counts` and `tasks`, and include `archived_done_count` in the response payload.

### 2. Alternatives Considered
- **Deleting closed-sprint rows from `runs`**: Rejected because `/api/v1/costs` analytics, audit history, and historical lookups require retaining run rows in SQLite.
- **Polling `list_sprints` on every 2-minute cycle**: Rejected to protect Vibe's 600 req/hr quota; piggybacking on the shared 5-minute `sync:board_state:last_ts` window costs at most 12 calls/hour per sprint-enabled board.

## Risks / Trade-offs

- **[Risk] A Vibe board uses a custom Russian/localized name for the Done column instead of `"DONE"`** → Mitigation: `tracker.done` is configurable in each external profile TOML, and `resolve_effective_task_state` matches both `TERMINAL_BOARD_STATUSES` (`done`, `closed`, `готово`, `выполнено`, `закрыто`, etc.) and `prof.tracker.done`.
- **[Risk] Existing already-done tasks on live boards were processed before `sprint_id` was recorded** → Mitigation: fallback date comparison against the active sprint's `start_day` / closed sprint's `end_day` archives pre-migration `done` tasks cleanly once their sprint closes, while keeping active-sprint `done` tasks visible until sprint close.
- **[Risk] Sibling session has uncommitted edits in `cli.py`, `store.py`, `control/service.py`, `vibe.py`** → Mitigation: implementation applies strictly additive changes compatible with both `HEAD` and the active working tree, verified in Docker via `bash check.sh all`.

## Migration Plan

1. Apply additive SQLite schema changes (`runs.sprint_id`, `board_sprints`) automatically on `StateStore.__init__`.
2. Deploy code and restart `autofixer-control.service` and `autofixer-telegram.service`.
3. Next 5-minute sync cycle refreshes GitHub closed states (`GH-1..3`), sprint states, and task `sprint_id`s; next supervisor sweep reconciles open board cards for already-merged / `already_done` tasks to `DONE`.
4. Rollback is safe: `runs.sprint_id` and `board_sprints` are additive and ignored by older builds.
