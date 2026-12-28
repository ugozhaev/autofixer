# Spec Delta

## ADDED Requirements

### Requirement: Sanitized task title and ticket URL persistence on runs
The state store and workflow engine SHALL store redacted `task_title` and validated `http`/`https` `ticket_url` metadata on run records. Secret-containing ticket titles SHALL never be persisted before secret rejection runs, and unsafe URL schemes SHALL be discarded.

#### Scenario: Clean ticket metadata is persisted with PII redaction
- **WHEN** a workflow executes a ticket with a title containing an email address and an `https://` ticket URL
- **THEN** the stored run record contains the PII-redacted `task_title` and the `https://` `ticket_url`

#### Scenario: Secret-bearing ticket title is never stored
- **WHEN** a workflow rejects a ticket whose title contains a raw credential or secret token
- **THEN** the rejected run record stores an empty `task_title` and emits the sanitized rejection event without leaking the secret

#### Scenario: Unsafe ticket URL scheme is stripped
- **WHEN** a run upsert receives a `ticket_url` with a non-HTTP scheme such as `javascript:` or `file://`
- **THEN** the stored `ticket_url` is normalized to an empty string

### Requirement: Aggregated task feed and task detail Control API
The Service API and HTTP Control API SHALL expose `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` (requiring `read` scope). Tasks SHALL be grouped by `(project_id, task_key)` around their latest run, returning `attempts_count`, cumulative `total_cost_usd` and `total_tokens`, active `current_stage`, attached `pending_approval`, and database-wide `status_counts` grouped into `all`, `active`, `attention`, `problem`, and `done`.

#### Scenario: Multiple retry runs collapse into a single task entry
- **WHEN** a task has five stored run versions and a client requests `GET /api/v1/tasks`
- **THEN** the response includes one task entry with `attempts_count: 5`, cumulative cost and tokens across all five runs, the latest run's status and summary, and accurate `status_counts`

#### Scenario: Filtering and sorting task feed by project, status group, and metric
- **WHEN** a client requests `GET /api/v1/tasks?project_id=proj-a&status_group=attention&sort=cost`
- **THEN** the API returns only tasks for `proj-a` that have a pending approval or `published` / `awaiting_approval` status, ordered by descending cumulative cost, while `status_counts` reflects the project-scoped totals across all status groups

#### Scenario: Task detail returns attempt history, timeline, and pending approval
- **WHEN** a client requests `GET /api/v1/tasks/proj-a/TASK-101`
- **THEN** the response includes the latest run, the full ordered list of past attempt runs, the stage timeline events for the latest run, and any pending approval linked to the task

#### Scenario: Unknown task returns 404
- **WHEN** a client requests `GET /api/v1/tasks/proj-a/NO-SUCH-TASK`
- **THEN** the API returns HTTP `404` with error `not_found`

### Requirement: Enriched project inspector and sprint HTTP endpoints
The Control API SHALL enrich `GET /api/v1/projects` and expose `GET /api/v1/projects/{project_id}` (`read` scope) with per-project daily spend (`daily_cost_usd`, `daily_tokens`), `active_runs`, last `board_poll` timestamp and pending queue count/keys, and repository delivery metadata. The Control API SHALL also expose `GET /api/v1/sprints` (`read` scope) and `POST /api/v1/sprints/refill` (`control` scope, idempotent).

#### Scenario: Project listing reports per-project daily budget usage and last poll
- **WHEN** a client with `read` scope requests `GET /api/v1/projects` after runs and a board poll have executed for `proj-a`
- **THEN** the `proj-a` object includes its configured budget limits alongside today's `daily_cost_usd`, `daily_tokens`, `active_runs`, and `last_poll` timestamp and pending count

#### Scenario: Project detail returns 404 for unknown project
- **WHEN** a client requests `GET /api/v1/projects/unknown-proj`
- **THEN** the API returns HTTP `404` with error `not_found`

#### Scenario: Sprint refill enforces control scope and idempotency
- **WHEN** a client with `read` scope sends `POST /api/v1/sprints/refill`
- **THEN** the API returns HTTP `403`, whereas a `control`-scoped request with an `Idempotency-Key` triggers `refill_sprint` once and returns the cached result on duplicate retries

### Requirement: Two-tab task feed and project-only tab layout
Both the Web UI and Herdr desktop mod SHALL organize content into two strictly separated tabs: a **Tasks** tab (top clickable status-summary counters, project filter, sorting, grouped task feed cards, and click-through task detail with contextual actions, timeline, attempt history, and diff) and a **Projects** tab (strictly project-scoped cards and click-through project detail with pause/resume, daily budgets, repos, sprint status/refill, and last poll info, with no embedded task list).

#### Scenario: Filtering tasks by project stays inside the Tasks tab
- **WHEN** an operator selects a project filter in the Tasks tab of the Web UI or Herdr panel
- **THEN** only tasks belonging to that project are displayed in the feed and the top status counters update for that project, while the Projects tab remains exclusively a project management and inspection view

#### Scenario: Clicking a task or project opens its dedicated detail view
- **WHEN** an operator clicks a task card in the Tasks tab or a project card in the Projects tab
- **THEN** the Herdr panel transitions to an inline detail screen with a back button and full metadata/actions, and the Web UI displays the full detail view in its companion detail pane

## MODIFIED Requirements

### Requirement: Built-in Web UI and optional Herdr desktop mod client
The `autofixer control` server SHALL serve a lightweight built-in Web UI over `/api/v1/*` and SSE showing grouped tasks, per-project status, budgets, quarantined tasks, multi-repo diffs, and approval/pause/merge actions. An optional standalone client mod for `herdr-app` SHALL consume the same HTTP Control API for compact desktop management without becoming a required dependency of core.

#### Scenario: Web UI reflects live run state via SSE
- **WHEN** a run transitions from `verifying` to `awaiting_approval` while an operator views the task feed or an open task detail pane
- **THEN** the Control API broadcasts the sanitized event over SSE and the Web UI updates the status counters, task feed, and open detail view to surface approve/reject controls without manual reload or losing the current selection
