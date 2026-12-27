# Proposal

## Why

Autonomous agent teams operating on sprint-enabled boards (such as Vibe) need incoming tickets and backlog items routed into the team's active sprint, controlled sprint capacity without manual dragging, and clear visibility into sprint progress and stalled approvals/reviews. Today `autofixer` creates tickets directly in the backlog, polls pending tasks without sprint awareness, and has no sprint refill, stalled-card alert, or `/sprint` summary command.

## What Changes

- Add optional sprint configuration (`[sprint]` in external project profiles: `use_active_sprint`, `refill_enabled`, `min_active_tasks`, `max_active_tasks`, `stalled_hours`, `digest_chat_id`) and optional `sprint_id` metadata on `Task`.
- Extend `TrackerAdapter` and `VibeTracker` with optional sprint operations (`get_active_sprint`, `move_to_active_sprint`, and passing `sprintId = "active"` on `create_task` and prioritizing active-sprint items in `list_pending` when `use_active_sprint = true`), while keeping sprintless trackers (`GitHub Issues`, `Forgejo Issues`) gracefully returning unsupported/empty defaults.
- Add `autofixer/workflows/sprints.py` implementing:
  - Active-sprint refill (`refill_active_sprint`): moves fresh/prioritized eligible backlog tasks into the active sprint up to `min_active_tasks` (never exceeding `max_active_tasks` and skipping excluded types such as `Epic`).
  - Sprint status & stalled-card detection (`build_sprint_summary`): aggregates task counts by stage/column, flags items stalled in approval/review beyond `stalled_hours`, and includes project token/USD spend from SQLite.
- Expose sprint operations through `ControlService`, CLI (`autofixer sprint status` / `autofixer sprint refill`), and Telegram (`/sprint [project_id]` for authorized operators).

## Capabilities

### New Capabilities
- `active-sprint-routing`: Route newly created intake/monitor tickets into the board's active sprint and prioritize active-sprint pending items when `sprint.use_active_sprint = true`.
- `sprint-refill-and-digest`: Automated backlog-to-active-sprint refill within configured capacity bounds, stalled approval/review detection, and unified `/sprint` + CLI `autofixer sprint` status reporting.

### Modified Capabilities

## Impact

- Affected modules: `autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/trackers/base.py`, `autofixer/trackers/vibe.py`, `autofixer/workflows/sprints.py` (new), `autofixer/control/service.py`, `autofixer/messengers/base.py`, `autofixer/cli.py`, `examples/profile.single-repo.toml`.
- Zero new runtime dependencies; all checks run offline in Docker (`bash check.sh all`).
- Deferred / out of scope: Creating/closing sprints via board APIs where the tracker MCP does not expose sprint lifecycle mutations (delegated to native scheduled auto-sprints on the board).
