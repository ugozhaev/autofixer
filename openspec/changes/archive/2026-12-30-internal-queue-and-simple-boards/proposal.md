# Proposal: Internal Queue and Simple External Boards

## Problem

Coupling Autofixer's 9-stage autonomous workflow directly to external tracker column names breaks on real-world heterogeneous boards (3-, 4-, 5-, or 9-column Vibe teams, GitHub/Forgejo open/closed issue trackers, or projects with no external board at all). Additionally:
- Polling only one `team` cuts off other boards/teams in the same project, while `team` mixes polling scope with ticket creation target.
- Rewriting external ticket descriptions, moving intermediate columns, and posting failure/deferral comments adds noise to shared human boards and fails when teams lack matching columns.
- Worker execution relies directly on transient board snapshots rather than a persistent internal queue, causing discrepancies between the operator UI and worker selection and risking reprocessing loops when a board has no `Deferred` column.
- GitHub and Forgejo adapters pass `assignee = "me"` literally instead of resolving the authenticated user login, and projects cannot attach multiple boards or project-specific instruction/skill files.

## Solution

1. **Unified Internal Queue in SQLite (`internal_tasks`):** All tasks (ingested from any external board or created locally for board-less projects) live in a single persistent `internal_tasks` table with the 9 canonical internal stages (`unlabeled`, `deferred`, `ready`, `in_progress`, `in_review`, `fixing`, `ready_to_merge`, `done`, `needs_attention`). The worker and Control API both operate on this table (priority desc, newest-first by default, dependency order). Re-polling an already-triaged task still in `TODO` never overwrites its internal stage or re-runs it until an operator explicitly requeues it.
2. **Minimal External Board Contract (`TODO` / `DONE` + PR link):** External boards act strictly as task sources (filtered by `assignee` and universal `TODO`/`open` state) and minimal sinks: Autofixer never rewrites ticket descriptions, never moves intermediate columns, and never posts failure/deferral comments. It writes only two things externally: a concise PR link comment when a PR is created, and closing (`DONE`/`closed`) after merge. External close/unassign syncs back into `internal_tasks`.
3. **Multi-board, Board-less (`local`), `create_team`, and `assignee = "me"`:** Profiles support optional `[[trackers]]` (multiple boards per project), `tracker.type = "local"` (or omitted `[tracker]` for board-less projects), `tracker.create_team` (separate creation target from poll scope), universal `columnCategory = ["TODO"]` polling on Vibe, and automatic `assignee = "me"` resolution in GitHub/Forgejo adapters.
4. **Project Instructions & Skills Context:** Profiles accept optional `instructions` and `skills` paths, and worker prompts automatically load configured instructions/skills plus repo `AGENTS.md`/`CLAUDE.md` excerpts strictly scoped to the selected project.
