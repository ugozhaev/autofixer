# Tasks: Internal Queue and Simple External Boards

- [x] 1. Extend `core/models.py` and `core/profiles.py` with `TrackerConfig.create_team`, `local` tracker support (optional `[tracker]`), multi-board `[[trackers]]`, and per-project `instructions` / `skills`.
- [x] 2. Add `internal_tasks` table and queue sync/state helpers to `observability/store.py` (including historical `runs` seeding, non-reprocessing of `deferred`/`needs_attention`, external close sync, and `create_local_task`).
- [x] 3. Add `LocalTracker` in `trackers/base.py`, update `VibeTracker` (`columnCategory=["TODO"]`, `create_team`, `DONE`-category resolution), and add `assignee = "me"` resolution to `GitHubIssuesTracker` and `ForgejoIssuesTracker`.
- [x] 4. Simplify external board interactions in `trackers/poller.py`, `workflows/engine.py`, `cli.py`, and `workflows/supervisor.py` to `TODO`/`DONE` + PR link only (zero description rewrites, zero intermediate column moves, zero failure/deferral noise comments).
- [x] 5. Wire `cli.py` worker loop and `control/service.py` task feed/queue/requeue/intake to `internal_tasks` across multi-board and `local` projects.
- [x] 6. Inject bounded project-scoped `instructions`, `skills`, and repo `AGENTS.md`/`CLAUDE.md` excerpts in `workflows/stages.py`.
- [x] 7. Add/update unit tests covering internal queue persistence, non-reprocessing of deferred/failed tasks, `local` board-less intake/execution, Vibe `columnCategory` + `create_team`, GitHub/Forgejo `assignee="me"`, minimal external writes, and project instructions/skills injection.
- [x] 8. Run `bash check.sh all` in Docker, archive OpenSpec change, update `STATE.md`, deploy to live runtime, and update external `THP` profiles.
