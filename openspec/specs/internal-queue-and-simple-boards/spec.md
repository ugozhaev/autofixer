# internal-queue-and-simple-boards Specification

## Purpose

TBD - created by archiving change internal-queue-and-simple-boards. Update Purpose after archive.

## Requirements

### Requirement: Persistent Internal Task Queue in SQLite
The state store SHALL maintain a persistent `internal_tasks` table keyed by `(board_id, task_key)` as the single source of truth for task scheduling and the 9 canonical pipeline stages (`unlabeled`, `deferred`, `ready`, `in_progress`, `in_review`, `fixing`, `ready_to_merge`, `done`, `needs_attention`).

#### Scenario: Re-polling a deferred or attention task still in external TODO does not re-run it
- **WHEN** an external task is synced into `internal_tasks`, triaged to `deferred` (or finishes in `needs_attention`), and remains in `TODO` / `open` on the external board on subsequent polls
- **THEN** re-syncing updates task metadata without resetting `stage`, and the worker excludes it from runnable candidates until an operator explicitly requeues it to `ready`

#### Scenario: Operator requeue moves internal stage to ready regardless of external board columns
- **WHEN** an operator requeues a `deferred` or `needs_attention` task via Control API (`note_and_requeue` or queue requeue)
- **THEN** `internal_tasks.stage` transitions to `ready` and the worker picks it up on the next poll cycle even on 2-state or board-less projects

#### Scenario: Board-less local projects create and execute tasks directly in internal_tasks
- **WHEN** a project profile omits `[tracker]` or sets `tracker.type = "local"` and an operator submits a task via intake
- **THEN** the task is created in `internal_tasks` under `local-<project_id>`, appears in Control API/UI, and executes through the standard worker pipeline

### Requirement: Minimal External Board Sink Contract (TODO / DONE + PR link)
External board integrations SHALL treat boards strictly as task sources (`TODO` / `open` filtered by `assignee`) and minimal sinks: autonomous execution SHALL NOT rewrite external ticket descriptions/titles, move intermediate columns, or post failure/deferral/crash comments. External writes during autonomous execution SHALL be limited to posting PR link(s) when a PR is created and transitioning to `DONE` / `closed` when completed/merged.

#### Scenario: Deferring a feature or failing a run leaves external ticket untouched
- **WHEN** the workflow defers a ticket as a feature or ends in `needs_attention` / `failed`
- **THEN** the internal stage updates in SQLite (`deferred` / `needs_attention`) while zero comments, column moves, or description edits are sent to the external tracker

#### Scenario: Publishing a PR posts only the PR link and merging closes the external ticket
- **WHEN** a run publishes PR URL(s)
- **THEN** the external ticket receives a concise PR link comment without intermediate column transitions, and once merged the external ticket transitions to its `DONE` / `closed` state

### Requirement: Universal Board Polling, Multi-Board Profiles, and Assignee Resolution
Profiles SHALL support optional `[[trackers]]` (multiple boards per project), `tracker.create_team` (decoupled from poll team filter), and `tracker.type = "local"`. `VibeTracker.list_pending()` SHALL poll via `columnCategory = ["TODO"]` regardless of custom column names, and `GitHubIssuesTracker` / `ForgejoIssuesTracker` SHALL resolve `assignee = "me"` to the authenticated user's login.

#### Scenario: Vibe polls all teams by columnCategory while creating tickets in create_team
- **WHEN** a Vibe profile sets `create_team = "TeamB"` and leaves `team = ""`
- **THEN** `list_pending()` polls open `TODO`-category tasks across all accessible teams assigned to `assignee`, while `create_task()` targets `TeamB`

#### Scenario: GitHub and Forgejo resolve assignee "me" via authenticated user endpoint
- **WHEN** `GitHubIssuesTracker` or `ForgejoIssuesTracker` is configured with `assignee = "me"`
- **THEN** the adapter resolves and caches the authenticated login from `/user` (or `/api/v1/user`) and filters open issues by that login

### Requirement: Project-Scoped Instructions and Skills Injection
Project profiles SHALL accept optional `instructions` and `skills` paths, and the agentic edit stage SHALL inject bounded, redacted excerpts of the active project's configured instructions, skills, and workspace `AGENTS.md`/`CLAUDE.md` files into the worker prompt.

#### Scenario: Worker prompt includes only the selected project's instructions and skills
- **WHEN** a task executes for `proj-ok` configured with project-specific instructions and skill files
- **THEN** the worker edit prompt includes excerpts from `proj-ok`'s instructions and skills without leaking instructions from unrelated projects
