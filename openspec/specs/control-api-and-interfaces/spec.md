# control-api-and-interfaces Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Unified Command/Query Service API
All control, query, approval, intake, and subscription operations SHALL be exposed through a single typed internal Service API in `autofixer/control/`. CLI commands, HTTP endpoints, Web UI, Herdr desktop mod, messengers, and MCP tools SHALL delegate to this Service API rather than duplicating business logic or mutating state files directly.

#### Scenario: Action from messenger and Web UI enforces identical policy and auditing
- **WHEN** an operator approves a feature plan via Telegram or via the Web UI
- **THEN** both invoke the same Service API approval command with an idempotency key, transition the run once, and emit the same journal audit event

### Requirement: Versioned HTTP/OpenAPI + SSE Control API with scoped auth
The system SHALL expose a versioned HTTP Control API (`/api/v1/*`) with:
- Auto-generated OpenAPI 3.1 schema (`GET /openapi.json`);
- Real-time Server-Sent Events stream (`GET /api/v1/events`);
- Scoped bearer token authentication (`read`, `intake`, `control`);
- `Idempotency-Key` support on all mutating endpoints;
- Default loopback or Tailscale interface binding;
- Strict prohibition of endpoints that weaken project profiles or execute arbitrary host commands.

#### Scenario: Read-only token cannot trigger control mutations
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/control/pause`
- **THEN** the API returns HTTP `403` and does not pause any worker

#### Scenario: Duplicate mutating request with same idempotency key is safe
- **WHEN** a client retries `POST /api/v1/runs/<id>/approve` with the same `Idempotency-Key`
- **THEN** the API returns the same successful outcome without executing the transition twice

### Requirement: Built-in Web UI and optional Herdr desktop mod client
The `autofixer control` server SHALL serve a lightweight built-in Web UI over `/api/v1/*` and SSE showing grouped tasks, per-project status, budgets, quarantined tasks, multi-repo diffs, and approval/pause/merge actions. An optional standalone client mod for `herdr-app` SHALL consume the same HTTP Control API for compact desktop management without becoming a required dependency of core.

#### Scenario: Web UI reflects live run state via SSE
- **WHEN** a run transitions from `verifying` to `awaiting_approval` while an operator views the task feed or an open task detail pane
- **THEN** the Control API broadcasts the sanitized event over SSE and the Web UI updates the status counters, task feed, and open detail view to surface approve/reject controls without manual reload or losing the current selection

### Requirement: Messenger gateway with whitelist auth and idea formalization
The system SHALL support pluggable messenger adapters (starting with Telegram) enforcing a strict operator allowlist of user/chat IDs. Authorized operators SHALL be able to query status, pause/resume projects, approve/reject pending plans, record raw ideas into an inbox, and request formalization of a message into a structured board ticket (with optional confirmation before board creation).

#### Scenario: Unauthorized messenger sender is ignored
- **WHEN** a message arrives from a user ID not listed in the configured allowlist
- **THEN** the gateway rejects it silently (or with a generic denial), executes no commands, and leaks no project or task information

#### Scenario: Authorized operator submits a task via messenger
- **WHEN** an authorized operator sends a bug or feature description via messenger
- **THEN** the intake pipeline sanitizes and structures the description into a draft ticket, routes it to the target board/project, and either creates it on the board or asks for one-click confirmation per policy

### Requirement: MCP server adapter over Service API
The system SHALL provide an MCP server interface (`autofixer mcp`) exposing read, intake, and control tools backed directly by the Service API and respecting the same token scopes and safety restrictions.

#### Scenario: External AI client queries status and submits an idea via MCP
- **WHEN** an authorized MCP client invokes `autofixer_status` or `autofixer_submit_intake`
- **THEN** the MCP adapter calls the corresponding Service API operation, validates arguments against its JSON Schema, and returns sanitized structured output

### Requirement: Two-step confirmed PR merge endpoint and post-merge hooks
The Service API and HTTP Control API SHALL expose `POST /api/v1/runs/{run_id}/merge` requiring `control` scope and `Idempotency-Key`. `confirm = false` SHALL run non-mutating preflight only; `confirm = true` SHALL merge PRs in `merge_order`, mark the run `merged`, emit an audit event, and run post-merge hooks. For `self_repair` runs when runtime deploy is enabled, runtime deployment SHALL succeed before `self_repair_needed` dependents are unblocked.

#### Scenario: Preflight returns readiness without merging any PR
- **WHEN** an operator with `control` scope sends `POST /api/v1/runs/<id>/merge` with `{"confirm": false}`
- **THEN** the API runs live `git merge-tree` conflict checks and provider status lookups, returns per-repo status, merge order, and any blockers, and performs zero remote merge calls.

#### Scenario: Confirmed merge aborts cleanly when any repository has conflicts
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and any repository in the run has merge conflicts or is unmergeable
- **THEN** the API aborts before merging any repository, returns `merged = false` with the exact blockers, and leaves the run status unchanged.

#### Scenario: Confirmed merge executes chain and unblocks waiting dependent tasks
- **WHEN** an operator sends `POST /api/v1/runs/<id>/merge` with `{"confirm": true}` and all preflight checks pass
- **THEN** all PRs merge in `merge_order`, the run status updates to `merged`, an audit event records the operator actor, a sanitized summary comment is posted to the tracker task, and any dependent tasks waiting on that blocker transition back to `todo`.

#### Scenario: Confirmed merge of self-repair PR deploys runtime before unblocking dependents
- **WHEN** an operator confirms merge of a `self_repair` run and `[runtime.deploy].enabled = true`
- **THEN** the post-merge hook fast-forwards and smoke-checks the clean runtime checkout, schedules/runs service restarts, and unblocks `self_repair_needed` dependent tasks only when deployment succeeds.

#### Scenario: Failed runtime deploy after self-repair merge keeps dependents blocked
- **WHEN** an operator confirms merge of a `self_repair` run, `[runtime.deploy].enabled = true`, and runtime deployment fails or rolls back
- **THEN** the PR merge status remains `merged`, the post-merge result records the deploy failure, and tasks blocked by `self_repair_needed` remain waiting rather than re-running against stale code.

#### Scenario: Read-only token cannot trigger preflight or confirmed merge
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/runs/<id>/merge`
- **THEN** the API returns HTTP `403` and invokes no provider merge calls.

### Requirement: Two-step Merge controls in Web UI, Herdr mod, and Telegram
The Web UI, Herdr desktop mod, and Telegram gateway SHALL require explicit two-step operator confirmation before merging a published run's PRs: step 1 triggers preflight (`confirm = false`) and displays the merge order and readiness/blockers; step 2 requires an explicit confirmation click (`confirm = true`) to execute the merge.

#### Scenario: Telegram inline two-step merge confirmation
- **WHEN** an authorized operator clicks `Смерджить PR` on a ready-PR alert in Telegram
- **THEN** the gateway runs preflight (`confirm = false`) and replies with the merge order, conflict status, and inline `Подтвердить мердж` / `Отмена` buttons, executing `confirm = true` only after the operator clicks `Подтвердить мердж`.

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

### Requirement: Runtime per-project budget and concurrency limit overrides
The Control API and budget manager SHALL allow `control`-scoped operators to override numeric project limits (`daily_cost_usd`, `daily_tokens`, `max_cost_usd_per_task`, `max_tokens_per_task`, `max_concurrency`) via `POST /api/v1/projects/{project_id}/limits` with `Idempotency-Key`, or reset them to profile defaults (`{"reset": true}`). Overrides SHALL be persisted in SQLite without mutating external profile files and SHALL never weaken non-numeric profile rules or global hard ceilings.

#### Scenario: Operator updates and resets project limits at runtime
- **WHEN** a `control`-scoped client sends `POST /api/v1/projects/proj-a/limits` with `{"daily_cost_usd": 35.0, "max_concurrency": 2}`
- **THEN** `BudgetManager` immediately enforces the updated limits across control and worker checks, `GET /api/v1/projects/proj-a` reports the effective `budgets`, baseline `default_budgets`, and `limits_overridden: true`, and a subsequent `{"reset": true}` restores the profile defaults

#### Scenario: Invalid or unauthorized limit changes are rejected
- **WHEN** a `read`-scoped client calls `POST /api/v1/projects/proj-a/limits` or a `control`-scoped client sends negative/zero/non-numeric limits or unknown profile fields such as `edit_paths`
- **THEN** the API returns HTTP `403` for insufficient scope or HTTP `400` for invalid/disallowed fields without altering active limits

### Requirement: Per-task dialog for additional information, requeue, and read-only AI Q&A
The Control API SHALL expose `GET /api/v1/tasks/{project_id}/{task_key}/messages` (`read` scope) and `POST /api/v1/tasks/{project_id}/{task_key}/messages` (`control` scope, `Idempotency-Key`) supporting modes `chat`, `note`, and `note_and_requeue` for both run-backed tasks and unrun queued board tasks (`board_queue_items`). All stored messages SHALL reject raw secrets and redact PII; persisted operator notes SHALL be injected into subsequent workflow executions for that task.

#### Scenario: Operator opens dialog and asks AI about an unrun queued task
- **WHEN** an operator opens `GET /api/v1/tasks/proj-a/TASK-99/messages` and posts `{"mode": "chat", "text": "What is this task about?"}` for a pending task present in `board_queue_items` with zero runs
- **THEN** both requests succeed with HTTP `200`, the AI prompt safely handles the absent `latest_run`, and messages are stored and returned without `404` or `500` errors

#### Scenario: Operator adds info and requeues a task
- **WHEN** a `control`-scoped operator posts `{"mode": "note_and_requeue", "text": "Repro steps with user@example.com"}` to `/api/v1/tasks/proj-a/TASK-1/messages`
- **THEN** the PII-redacted note is stored in the task dialog thread, posted as a comment to the tracker ticket, quarantine (if any) is released, the ticket is transitioned to `todo`, and the next workflow run receives the note in its task context

#### Scenario: Operator asks read-only AI about a specific task
- **WHEN** a `control`-scoped operator posts `{"mode": "chat", "text": "Why did the last attempt fail?"}` to `/api/v1/tasks/proj-a/TASK-1/messages` with a configured LLM router
- **THEN** the service queries the read-only LLM router grounded only in sanitized task metadata, stage events, diff excerpt, and thread history, records usage against the project budget, stores both messages, and returns the AI reply

#### Scenario: Secret-bearing dialog message is rejected
- **WHEN** a client submits a message containing a raw credential or API token to `/api/v1/tasks/proj-a/TASK-1/messages`
- **THEN** the API returns HTTP `400` and persists nothing to SQLite or the external tracker

### Requirement: Per-project dialog for AI Q&A, project notes, and scoped intake
The Control API SHALL expose `GET /api/v1/projects/{project_id}/messages` (`read` scope) and `POST /api/v1/projects/{project_id}/messages` (`control` scope, `Idempotency-Key`) supporting modes `chat`, `note`, and `intake`. Messages SHALL be sanitized at ingress and persisted per project without mixing into task threads.

#### Scenario: Operator discusses project health or submits scoped intake via project dialog
- **WHEN** a `control`-scoped operator posts `{"mode": "note", "text": "Freeze risky refactors this week"}` or `{"mode": "intake", "text": "Add healthcheck metric"}` to `/api/v1/projects/proj-a/messages`
- **THEN** the sanitized message is persisted in `proj-a`'s project dialog thread, `intake` mode creates an intake entry scoped to `proj-a`, and `GET /api/v1/projects/proj-a/messages` returns the ordered project thread without task messages

### Requirement: External tracker board-status sync and effective task completion state
The Control API and poller SHALL synchronize live tracker `board_status` and `sprint_id` and compute `effective_status` and `status_group` (`active`, `queued`, `attention`, `problem`, `done`) separately from `last_run_status`, treating `merged`, `already_done`, `obsolete`, `approved`, `skipped_type`, and the project's configured `done` column as terminal `done` states.

#### Scenario: Externally closed task leaves the problem bucket automatically
- **WHEN** a task's last local run status is `failed` and an external agent or developer moves the ticket on the tracker to `DONE`, `closed`, or the project's configured `tracker.done`
- **THEN** the next poll cycle or `POST /api/v1/tasks/proj-a/TASK-1/sync` records the live `board_status`, sets `effective_status` to `closed_externally` and `status_group` to `done`, while preserving `last_run_status: "failed"` for auditability

#### Scenario: Budget-exhausted task moves to queued as soon as limits are raised
- **WHEN** a task's last local run status is `budget_exhausted`, its live `board_status` is the project's `todo` column, and an operator raises the project's daily budget limit above current daily spend
- **THEN** `GET /api/v1/tasks` immediately reports `effective_status: "queued"` and `status_group: "queued"` (moving it out of `problem`) while keeping `last_run_status: "budget_exhausted"` in task details

#### Scenario: Requeued task in todo column reflects queued state instead of stale failure
- **WHEN** a previously `failed` or `needs_info` task is moved back to the tracker's `todo` column externally or via `note_and_requeue`
- **THEN** after sync `GET /api/v1/tasks` reports `effective_status: "queued"` and `status_group: "queued"` until a worker claims and starts a new run

#### Scenario: Obsolete audit task is grouped under done rather than problem
- **WHEN** a task's latest run status is `obsolete`
- **THEN** `GET /api/v1/tasks` reports `effective_status: "obsolete"` and `status_group: "done"`

### Requirement: Multi-dimensional cost analytics by model, task, project, and day
The ledger, run store, and Control API SHALL record `model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens`, and `duration_ms` on LLM usage entries and expose `GET /api/v1/stats`, backwards-compatible `GET /api/v1/costs` (`read` scope, `period=today|7d|30d|all`, optional `project_id`), and MCP tool `autofixer_stats`. Responses SHALL return cost, token, duration, outcome, average, and dialog totals plus breakdowns by project, task, model, day, status, and stage, labeling untagged legacy rows honestly.

#### Scenario: Cost analytics breaks down spend by model, task, and project
- **WHEN** multiple workflow runs and LLM invocations occur across two models, two tasks, and two projects (including completed and failed outcomes) and a `read`-scoped client requests `GET /api/v1/stats?period=7d` or `GET /api/v1/costs?period=7d`
- **THEN** both endpoints return exact totals (cost, tokens, calls, runs, tasks, completed/failed counts, success rate, active duration, per-task/per-run averages, and separated dialog totals) alongside `by_model`, `by_task`, `by_project`, `by_day`, `by_status`, and `by_stage` breakdowns, and filtering with `project_id=proj-a` scopes totals and all breakdowns strictly to `proj-a`

#### Scenario: Legacy usage rows without model tags are preserved transparently
- **WHEN** `budget_usage` contains historical rows with empty `model`, empty `stage`, or zero `duration_ms`
- **THEN** `GET /api/v1/stats` and `GET /api/v1/costs` include their cost and tokens in totals and project/task/day breakdowns and group them under explicit legacy buckets in `by_model` and `by_stage`

#### Scenario: Zero-cost runs in period are still reflected in run, status, and duration statistics
- **WHEN** a workflow run completes with zero LLM spend (such as a `skipped_type`, `rejected`, or `paused` run) within the requested period
- **THEN** `GET /api/v1/stats` counts it in `totals.runs_count`, `by_project`, `by_day`, and `by_status` without distorting cost ledger totals

#### Scenario: Read-only MCP tool returns statistics and rejects invalid periods
- **WHEN** a client invokes MCP tool `autofixer_stats` with `{"period": "7d", "project_id": "proj-a"}`
- **THEN** the MCP server returns the scoped statistics payload; invalid `period` values return an error response without mutating state

### Requirement: Limit editor, task/project dialogs, and cost analytics tab in Web UI and Herdr mod
Both the built-in Web UI (including Telegram Mini App) and the Herdr desktop mod SHALL expose three separated tabs (**Tasks** / «Задачи», **Projects** / «Проекты», **Statistics** / «Статистика»), providing a per-project limit editor and project dialog in **Projects**, task dialog, execution duration, and live `board_status` sync in **Tasks**, and period/project-filtered KPIs, five breakdowns (Projects, Tasks, Models, Days, Statuses), averages, and a Cost-vs-Time metric toggle in **Statistics**.

#### Scenario: Operator navigates dialogs and cost breakdowns in Herdr and Web UI
- **WHEN** an operator opens the Limits or Dialog modal on a project, opens the Dialog modal on a task, or switches to the **Статистика** tab, toggles between Cost and Time metrics, and browses Projects/Tasks/Models/Days/Statuses breakdowns
- **THEN** both the Herdr mod and the Web UI preserve Limits and Dialog workflows without regressions, display the renamed **Статистика** tab (retaining the daily spend badge) with cost, active duration, per-task/per-project averages, and completion rates, and maintain tab and selection state

### Requirement: Interactive dialog session registry and incremental usage metering
The Control API and state store SHALL manage interactive dialog sessions (`/api/v1/dialog-sessions` and per-session `sync`/`close` endpoints with `control` scope for mutations and `read` scope for listing). The system SHALL incrementally ingest token and model deltas from supported local CLI logs into `budget_usage` (`stage = "interactive_dialog"`, `tier = "interactive"`) without double-counting, resolving USD cost via `ModelCatalog` when omitted.

#### Scenario: Interactive dialog spend is metered idempotently into budgets and task totals
- **WHEN** an interactive dialog session is registered for `(proj-a, TASK-1)` and its local agent log records two assistant turns with input/output tokens and model names
- **THEN** syncing the session computes delta tokens and USD cost, records them once into `budget_usage` under `proj-a`, updates `GET /api/v1/costs` (`by_model`, `by_task`, `by_project`, `by_day`) and `GET /api/v1/tasks/proj-a/TASK-1` totals, and a repeated sync with no new turns records zero additional spend

#### Scenario: Project-scoped interactive dialog attributes spend to the project without fabricating a task
- **WHEN** an interactive dialog session is registered for `proj-a` with an empty `task_key` and records usage
- **THEN** `GET /api/v1/costs` includes the spend in `proj-a` totals, `by_model`, and `by_day`, and groups it under an explicit project-dialog bucket in `by_task`

#### Scenario: Read-only token cannot register or sync dialog sessions
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/dialog-sessions` or `POST /api/v1/dialog-sessions/dlg-1/sync`
- **THEN** the API returns HTTP `403` and creates or modifies no session or budget records

### Requirement: Tracker-agnostic dialog bridge endpoints, MCP tools, and CLI helper
The Control API, MCP server, and `autofixer dialog-tracker` CLI SHALL expose tracker read/write operations (list/get tasks, post comment, update description/column/requeue, create task) backed by each project's configured tracker adapter. Mutations SHALL require `control` scope with `Idempotency-Key`, reject raw secrets, redact PII, preserve optimistic locking, and immediately synchronize `board_status` and `dialog_messages`.

#### Scenario: Interactive agent posts findings and requeues a ticket through the tracker bridge
- **WHEN** an authorized interactive agent invokes `POST /api/v1/tasks/proj-a/TASK-1/tracker/update` (or the equivalent MCP tool / `autofixer dialog-tracker` command) to append findings to the description and move the ticket to `todo` with `requeue: true`
- **THEN** the service sanitizes the text, updates the remote tracker ticket via the project's adapter, releases quarantine if present, updates `board_status` in SQLite immediately, and records the sanitized entry in `dialog_messages`

#### Scenario: Interactive agent reads full ticket details and posts a comment
- **WHEN** an authorized client requests `GET /api/v1/tasks/proj-a/TASK-1/tracker` and then posts a comment via `POST /api/v1/tasks/proj-a/TASK-1/tracker/comment`
- **THEN** the read returns the live ticket title, description, status, labels, version, and comments, and the comment write posts to the tracker and appends a synced entry to the task's dialog thread

#### Scenario: Secret-bearing tracker write is rejected before calling external tracker
- **WHEN** a client submits a comment, description update, or new ticket containing a raw credential or API token to any tracker bridge endpoint or MCP tool
- **THEN** the API returns HTTP `400` (or MCP error) and performs zero external tracker calls or database writes

#### Scenario: Read-only token cannot mutate tracker state
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/tasks/proj-a/TASK-1/tracker/comment` or `POST /api/v1/projects/proj-a/tracker/tasks`
- **THEN** the API returns HTTP `403` and performs zero tracker mutations

### Requirement: Cached external service availability monitoring and Control API exposure
The Control API SHALL expose `GET /api/v1/services` (`read` scope) and `POST /api/v1/services/check` (`control` scope, optional `project_id`), and enrich `GET /api/v1/status`, `GET /api/v1/projects`, and `GET /api/v1/projects/{project_id}` with cached read-only service health summaries (`ok`, `auth_error`, `unreachable`, `error`, `unknown`). Probes SHALL be derived dynamically from loaded profiles and runtime config without leaking tokens or blocking status reads.

#### Scenario: Auth failure on a tracker surfaces immediately as auth_error without leaking secrets
- **WHEN** a configured tracker endpoint responds with HTTP `401` (or lacks credentials) during a service check
- **THEN** `GET /api/v1/services` and `GET /api/v1/status` report that tracker with `status: "auth_error"` and a sanitized detail (such as `HTTP 401`), every project linked to that tracker includes the same `auth_error` entry in its `services` list, and no authorization token appears in the response

#### Scenario: Per-project linked services isolate project-specific dependencies
- **WHEN** `proj-a` configures a Vibe tracker, Bitbucket and Forgejo hosting, and an MCP server while `proj-b` configures only a GitHub tracker and Docker runner
- **THEN** `GET /api/v1/projects/proj-a` returns health entries for its Vibe tracker, Bitbucket, Forgejo, MCP server, and Docker runner, whereas `GET /api/v1/projects/proj-b` returns only its GitHub tracker and Docker runner

#### Scenario: Read-only token cannot trigger active service re-probe
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/services/check`
- **THEN** the API returns HTTP `403`, whereas a `control`-scoped client triggers a live re-check and receives the refreshed snapshot

### Requirement: Service status indicators in Herdr panel and Web UI
Both the Herdr desktop mod and the built-in Web UI SHALL display shared service availability indicators (including configured trackers and any degraded service) in the top panel header, compact linked-service status indicators on project cards, and a detailed linked-services section with a manual re-check button inside the project detail view.

#### Scenario: Operator inspects top-bar tracker availability and project linked services
- **WHEN** a tracker returns `auth_error` and a hosting provider returns `ok`
- **THEN** the Herdr panel and Web UI display the degraded tracker badge prominently in the top bar with explanatory tooltip and click-to-recheck, show per-project service dots on project cards, and list each linked service's status, detail, and latency in the project detail view

### Requirement: Automatic removal of completed tasks from default feed upon sprint closure
For sprint-enabled boards, default `GET /api/v1/tasks` SHALL hide `done` tasks completed in a closed sprint while keeping all non-`done` tasks visible. The endpoint SHALL return `archived_done_count` and include archived `done` tasks when `include_archived=true` is requested.

#### Scenario: Completed task stays visible during its active sprint and disappears once the sprint closes
- **WHEN** a task finishes in `status_group: "done"` while assigned to sprint `S1` (`status: "active"`)
- **THEN** `GET /api/v1/tasks` includes the task during sprint `S1`; once sprint `S1` transitions to `status: "closed"`, default `GET /api/v1/tasks` excludes it and increments `archived_done_count`, while `GET /api/v1/tasks?include_archived=true` still returns it

#### Scenario: Legacy done task without sprint_id rolls off once a newer sprint starts
- **WHEN** a `done` task on a sprint-enabled board has an empty `sprint_id` and its last update predates the active sprint's `start_day` (or falls on or before a closed sprint's `end_day`)
- **THEN** default `GET /api/v1/tasks` treats it as archived and excludes it while returning it under `include_archived=true`

#### Scenario: Open or problematic task from a closed sprint remains visible
- **WHEN** a task in sprint `S1` has `status_group: "problem"` or `"attention"` and sprint `S1` closes
- **THEN** default `GET /api/v1/tasks` continues to display the task so unfinished work is never silently dropped

#### Scenario: Sprint-less issue tracker hides done tasks immediately with archive access
- **WHEN** a project uses a sprint-less issue tracker (such as GitHub Issues or Forgejo Issues) and a task reaches `status_group: "done"`
- **THEN** default `GET /api/v1/tasks` archives the task (incrementing `archived_done_count`) while `GET /api/v1/tasks?include_archived=true` still returns it with its `tracker_type` and `board_id`

### Requirement: Per-task queue priority ordering and execution hold
The state store, worker poll loop, and Control API SHALL support per-task queue priority (`-1000..1000`) and execution hold (`held`) keyed by `(board_id, task_key)` via `POST /api/v1/tasks/{project_id}/{task_key}/queue` (`control` scope, `Idempotency-Key`) and MCP tool `autofixer_set_task_queue`. The worker SHALL skip held tasks before classification or claiming with zero LLM tokens and SHALL order eligible pending tasks by descending priority ahead of fresh-first board order.

#### Scenario: Boosted task is claimed ahead of earlier pending tasks
- **WHEN** a board has pending tasks `TASK-1`, `TASK-2`, and `TASK-3` and an operator sends `POST /api/v1/tasks/proj-a/TASK-3/queue` with `{"action": "top"}`
- **THEN** `TASK-3` receives a higher priority than `TASK-1` and `TASK-2`, appears at `queue_position: 1` in `GET /api/v1/tasks`, and is ordered first by the worker on the next poll cycle

#### Scenario: Held task is excluded from autonomous execution without spending tokens
- **WHEN** an operator sends `POST /api/v1/tasks/proj-a/TASK-1/queue` with `{"action": "hold", "reason": "Waiting on design"}`
- **THEN** the worker skips `TASK-1` before triage classification or claiming, `GET /api/v1/tasks` reports `held: true`, `effective_status: "held"`, and `queue_position: null`, and a subsequent `{"action": "unhold"}` restores it to runnable queued order

#### Scenario: Unauthorized or secret-bearing queue update is rejected
- **WHEN** a `read`-scoped client calls `POST /api/v1/tasks/proj-a/TASK-1/queue` or a `control`-scoped client passes an out-of-range priority or secret-bearing reason
- **THEN** the API returns HTTP `403` for insufficient scope or HTTP `400` for invalid input without modifying queue state

### Requirement: Pending board queue visibility and UI queue controls
The poller SHALL snapshot pending board tasks into SQLite so tasks with zero prior runs appear in `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` alongside their live `queue_position`, `queue_priority`, and `held` state. Both the Herdr desktop mod and Web UI SHALL display queue position and hold badges and provide controls to move a task up, down, to top, to bottom, or toggle execution hold.

#### Scenario: Unrun pending board task is visible and controllable from the task feed
- **WHEN** a board poll discovers a new `TO DO` ticket `TASK-99` with zero prior runs
- **THEN** `GET /api/v1/tasks?status_group=queued` includes `TASK-99` with `attempts_count: 0`, `effective_status: "queued"`, and its computed `queue_position`, and `GET /api/v1/tasks/proj-a/TASK-99` returns its detail view so an operator can reorder or hold it before any attempt runs

### Requirement: Telegram Mini App initData authentication and short-lived session exchange
The Control HTTP API SHALL expose `POST /api/v1/auth/telegram` and `GET /api/v1/auth/session`. When configured with a bot token and operator allowlist, `POST /api/v1/auth/telegram` SHALL verify the `HMAC-SHA256` signature, `auth_date` freshness, and allowlist membership, persist a `SHA-256`-hashed `control`-scoped session (`actor = "tgapp:<user_id>"`) in SQLite with sliding TTL (default 30 days), return `{ok, token, scope, expires_at, user}`, and set an `HttpOnly; SameSite=Lax` cookie (`Secure` under HTTPS). Requests SHALL authenticate via Bearer or cookie, re-check live allowlist membership, and reject cross-site cookie-only `POST` mutations.

#### Scenario: Authorized Telegram user exchanges valid initData for session token
- **WHEN** an allowlisted Telegram user opens the Mini App and sends valid, non-expired `initData` to `POST /api/v1/auth/telegram`
- **THEN** the server stores only the `SHA-256` hash of the issued token in SQLite, returns HTTP `200` with the session token, expiry timestamp, and user summary, sets an `HttpOnly; SameSite=Lax` cookie (`Secure` under HTTPS), and authenticates subsequent `/api/v1/*`, `/api/v1/auth/session`, and `/api/v1/events` requests via either the Bearer token or the cookie

#### Scenario: Persistent session survives Control API restarts and stale initData
- **WHEN** `autofixer-control` restarts after issuing a Telegram Mini App session and the client later reloads with the persisted session cookie (even if `tg.initData` has an expired `auth_date`)
- **THEN** `GET /api/v1/auth/session` and `/api/v1/*` continue returning HTTP `200` with `control` scope without requiring fresh `initData`, and sliding activity refreshes the session expiry

#### Scenario: Removing user from allowlist immediately invalidates existing persistent sessions
- **WHEN** a user has an active unexpired persistent Telegram session in SQLite and their `user.id` is removed from `AUTOFIXER_TELEGRAM_ALLOWED_USERS` (or Telegram auth is disabled)
- **THEN** subsequent requests bearing that session token or cookie return HTTP `401` and cannot access `/api/v1/*`

#### Scenario: Cross-site cookie-only POST request is rejected
- **WHEN** a `POST /api/v1/*` request relies solely on the session cookie (no `Authorization: Bearer` header) and carries a mismatched `Origin` header or non-JSON `Content-Type`
- **THEN** the server rejects the request with HTTP `403` without executing the mutation

#### Scenario: Invalid signature, expired auth_date, or non-allowlisted user is rejected
- **WHEN** a client sends tampered `initData`, an `auth_date` outside the freshness window, or valid `initData` from a user ID outside `AUTOFIXER_TELEGRAM_ALLOWED_USERS`
- **THEN** the server returns HTTP `401` (bad/expired signature) or HTTP `403` (unauthorized user), logs the sanitized failure reason without secrets or PII, and issues no session token or cookie

#### Scenario: Endpoint fails closed when Telegram Mini App auth is not configured
- **WHEN** `POST /api/v1/auth/telegram` is called while no bot token or empty allowlist is configured on `autofixer-control`
- **THEN** the server returns HTTP `403` or `503` and issues no session token or cookie

### Requirement: Telegram bot Mini App launcher and persistent menu button
When `AUTOFIXER_TELEGRAM_WEBAPP_URL` is configured with an `https://` URL, the Telegram bot adapter SHALL configure a persistent `web_app` chat menu button (`Панель`) on startup and expose `/app` (alias `/panel`) and `/start` replies containing an inline `web_app` button opening the Mini App for authorized operators. Non-HTTPS URLs SHALL be rejected or ignored.

#### Scenario: Authorized operator invokes /app or opens menu button
- **WHEN** an allowlisted operator sends `/app` or `/start` in a private chat while `AUTOFIXER_TELEGRAM_WEBAPP_URL` is set to an `https://` URL
- **THEN** the bot replies with an inline `web_app` button pointing to the configured URL, and startup registers the chat menu button via `setChatMenuButton`

#### Scenario: Non-HTTPS webapp URL is refused
- **WHEN** `AUTOFIXER_TELEGRAM_WEBAPP_URL` is configured with a non-HTTPS scheme such as `http://` or `javascript:`
- **THEN** the bot does not attach `web_app` buttons or register a menu button

### Requirement: Mobile-responsive Web UI and Telegram Mini App parity
The embedded Web UI (`/`, `/app.js`, `/style.css`) SHALL detect Telegram Mini App context (`window.Telegram.WebApp`), probe `GET /api/v1/auth/session` with `credentials: "same-origin"` before falling back to `POST /api/v1/auth/telegram`, support cookie-authenticated REST and auto-reconnecting SSE across server restarts, hide manual token inputs inside Telegram, support `?task=`/`?tab=` deep-links and `BackButton`, offer a `tg.close()` prompt when both cookie and `initData` expire, and adapt to single-column mobile navigation.

#### Scenario: Mini App auto-authenticates and adapts to mobile viewport
- **WHEN** an operator opens the embedded Web UI inside Telegram Mini App for the first time (no cookie yet) on a narrow screen
- **THEN** `GET /api/v1/auth/session` returns `401`, the client calls `WebApp.ready()` and `WebApp.expand()`, exchanges `initData` via `POST /api/v1/auth/telegram`, hides the manual Bearer token bar, renders single-column list-to-detail navigation with a back button, and remains fully usable in a regular desktop browser with manual Bearer token login

#### Scenario: Mini App resumes via persisted cookie without calling initData auth
- **WHEN** an operator reopens or reloads a minimized Telegram Mini App whose `HttpOnly` session cookie is still valid
- **THEN** the Web UI calls `WebApp.ready()` and `WebApp.expand()`, validates the session via `GET /api/v1/auth/session`, connects immediately without invoking `POST /api/v1/auth/telegram`, and keeps live updates running after server restarts via SSE reconnect

### Requirement: Intake Analysis Preview and Routing Approval Override HTTP Contract
The HTTP Control API SHALL extend `POST /api/v1/intake` (`intake` scope, `Idempotency-Key`) to accept `create_ticket`, `auto_intent`, `dry_run`, `task_type`, and `labels`, and SHALL extend `POST /api/v1/approvals/{approval_id}/approve` (`control` scope) to accept an optional `project_id` override when finalizing an `intake_routing` approval.

#### Scenario: HTTP intake supports dry-run analysis, idea classification, and auto-routed ticket creation
- **WHEN** an `intake`-scoped client sends `POST /api/v1/intake` with `{"source": "web-ui", "text": "...", "project_id": "", "dry_run": true}` followed by `create_ticket: true, auto_intent: true`
- **THEN** the first call returns HTTP `200` with intent/routing analysis and draft preview without side effects, and the second call returns HTTP `200` with `action` (`ticket_created`, `saved_idea`, or `needs_clarification`) and routing metadata

#### Scenario: Read-only token cannot invoke intake or routing approval
- **WHEN** a `read`-scoped client sends `POST /api/v1/intake` or `POST /api/v1/approvals/{id}/approve`
- **THEN** the API SHALL return HTTP `403` without invoking classification or board writes

#### Scenario: Approving intake_routing via HTTP with explicit project override
- **WHEN** a `control`-scoped client sends `POST /api/v1/approvals/{id}/approve` with `{"project_id": "proj-b"}`
- **THEN** the API SHALL create the ticket on `proj-b`'s board and return the created `ticket_key` and `project_id`

### Requirement: Analyzer-First Ticket and Idea Creation in Web UI, Telegram Mini App, and Herdr Mod
The Web UI (also serving the Telegram Mini App) and Herdr desktop mod SHALL provide a top-level `+ Тикет` flow where operators submit free-form text without needing to know project IDs, run analyzer intent and project routing by default (supporting ticket creation, idea saving, dry-run preview, and optional manual override), resolve ambiguous routing inline (project ticket vs keep as idea), and always display a clear report of the action taken.

#### Scenario: Operator submits text from Web UI, Telegram Mini App, or Herdr and sees action report
- **WHEN** an operator opens `+ Тикет`, enters free-form text without choosing a project, and submits
- **THEN** the panel SHALL report whether a ticket was created (with target project, rationale, and clickable link), an idea was saved to inbox (with rationale and optional promote-to-ticket action), or clarification is needed, refresh the task feed on ticket creation, and support Telegram Mini App back navigation

#### Scenario: Operator resolves ambiguous routing inline in the panel
- **WHEN** submitting text returns `needs_clarification` with a pending `intake_routing` approval
- **THEN** the panel SHALL display the analyzer's suggestion, rationale, one-click project choices, and a «Сохранить как идею» option, and SHALL report the final action once the operator chooses

### Requirement: Analyzer-First Messenger Intake and Action Reporting
The messenger gateway SHALL route authorized operator plain-text messages in private chats, `/task <text>`, and project-less `/intake` requests through automatic intent and project analysis without requiring `project_id`, ask via inline buttons (candidate projects + keep as idea) when unclear, and always reply with a clear summary of the action taken.

#### Scenario: Private message or /task auto-routes to ticket or idea and reports outcome
- **WHEN** an authorized operator sends a plain-text message in a private chat or `/task <text>` and the analyzer confidently classifies it as a ticket or an idea
- **THEN** the gateway SHALL execute the corresponding action via `submit_intake` and reply with a clear Russian report stating where it was placed (project, ticket key and link, or ideas inbox) and the routing rationale

#### Scenario: Ambiguous messenger intake offers inline project and idea buttons
- **WHEN** analyzer-first messenger intake returns `needs_clarification` with a pending `intake_routing` approval
- **THEN** the gateway SHALL reply with the analyzer's rationale and inline buttons to create a ticket in a chosen project or keep the item as an idea in inbox, and SHALL send a confirmation report after the operator clicks a button

### Requirement: Runtime deploy status and control endpoint
`GET /api/v1/status` (`read` scope) SHALL include a sanitized `runtime_deploy` summary (`enabled`, `runtime_dir`, `current_sha`, `last_status`, `last_deployed_at`, `last_error`). The Service API and HTTP Control API SHALL also expose `POST /api/v1/runtime/deploy` requiring the `control` scope and supporting `Idempotency-Key` and `{"dry_run": bool}` to trigger an explicit operator runtime update from the trusted remote branch.

#### Scenario: Read-only token cannot invoke runtime deploy endpoint
- **WHEN** a client authenticated with a `read` or `intake` token sends `POST /api/v1/runtime/deploy`
- **THEN** the API returns HTTP `403` without executing any Git or service commands.

#### Scenario: Control token triggers dry-run or live runtime deploy
- **WHEN** a client authenticated with a `control` token sends `POST /api/v1/runtime/deploy` with `{"dry_run": true}`
- **THEN** the API returns the preflight deploy status (`current_sha`, `target_sha`, `update_available`, `clean`) without mutating the runtime checkout or restarting services.

### Requirement: Persistent Telegram session logout and operator revocation
The Control HTTP API and CLI SHALL support explicit revocation of persistent Telegram sessions: `POST /api/v1/auth/logout` SHALL revoke the caller's active session and clear the cookie; `POST /api/v1/auth/sessions/revoke` (`control` scope) SHALL revoke all or user-scoped sessions; and `autofixer revoke-sessions` SHALL revoke matching sessions directly in SQLite offline.

#### Scenario: Operator revokes a single session via logout or all sessions via control endpoint
- **WHEN** an authenticated Mini App client calls `POST /api/v1/auth/logout` or a `control`-scoped client calls `POST /api/v1/auth/sessions/revoke`
- **THEN** the matching `web_sessions` rows are marked revoked in SQLite, `logout` emits an expired `Set-Cookie` header, and subsequent requests using any revoked token or cookie immediately return HTTP `401`

#### Scenario: Read-only token cannot revoke other sessions
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/auth/sessions/revoke`
- **THEN** the API returns HTTP `403` and revokes zero sessions

#### Scenario: Offline CLI revokes sessions directly in SQLite
- **WHEN** an operator runs `autofixer revoke-sessions` (optionally with `--user-id <id>`) against the state directory
- **THEN** all matching active `web_sessions` rows in `state.db` are marked revoked and subsequent `autofixer-control` startups reject those tokens with HTTP `401`

### Requirement: Execution duration instrumentation and historical timing attribution
The workflow engine, LLM router, and state store SHALL record `started_at`, `finished_at`, and active `duration_seconds` on `runs` and `duration_ms` on `budget_usage`, flushing authoritative ledger spend on terminal or error exits. Active run duration SHALL exclude human wait intervals (approval pauses, PR review waits, and subsequent dialogs). Pre-migration runs without `duration_seconds` SHALL use a gap-segmented historical fallback flagged via `duration_estimated` metadata.

#### Scenario: Active execution duration excludes approval wait and post-publish PR merge delay
- **WHEN** a run executes for 30 seconds, pauses in `awaiting_approval` for 2 hours, resumes and publishes after 45 seconds, and is later merged 3 hours after publication
- **THEN** the run's recorded `duration_seconds` reflects only the active execution time (~75 seconds) rather than the 5+ hour calendar span, and `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` report that active duration

#### Scenario: Historical run timing excludes post-run events and dialog chats
- **WHEN** a legacy run has `duration_seconds = 0` in SQLite, execution events spanning 120 seconds, and a `pr_merged` event or `dialog_chat` usage record logged 4 hours later under the same `run_id`
- **THEN** the historical fallback estimator ignores post-run and dialog timestamps, computes ~120 seconds for the run, and flags it in `duration_estimated_runs` / `duration_estimated: true`

#### Scenario: Failed or aborted run preserves authoritative ledger spend
- **WHEN** a workflow run records LLM usage in `budget_usage` and exits with `failed` or an unexpected error before final summary assembly
- **THEN** the state store persists the run's active `duration_seconds`, `finished_at`, and at least the ledger's recorded `tokens_used` and `cost_usd` without exposing secrets or PII

### Requirement: Runtime model switching across Control API, UI, MCP, and Telegram
The Control API, MCP adapter, Web UI / Telegram Mini App, Herdr mod, and Telegram bot SHALL allow operators to inspect catalog tiers and set or reset live global and per-project model overrides (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`, `/model`, MCP tools `autofixer_list_models` and `autofixer_set_models`) without restarting services.

#### Scenario: Operator switches global worker model to a strong tier via API or UI
- **WHEN** an authenticated `control` request posts `{"worker": "strong-tier"}` to `/api/v1/models`
- **THEN** the override is persisted in SQLite `runtime_flags`, immediately returned by `GET /api/v1/models`, emitted over SSE, and used by the next worker run without restart.

#### Scenario: Operator resets project override to inherit global defaults
- **WHEN** an authenticated `control` request posts `{"reset": true}` to `/api/v1/projects/{project_id}/models`
- **THEN** the per-project override is cleared and the project immediately inherits the global override or `models.toml [defaults]`.

### Requirement: Live executor session Control API and task metadata exposure
The Service API and HTTP Control API SHALL expose live session inspection, redacted step streaming, non-destructive pause, direct operator messaging, container terminal attach descriptors, workflow resume, and session close under `/api/v1/runs/{run_id}/session*` with scoped auth (`read` / `control` + `Idempotency-Key`) and OpenAPI 3.1 entries. `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` SHALL include a compact `live_session` summary when active or paused.

#### Scenario: Task detail surfaces live session metadata for active and paused runs
- **WHEN** a client requests `GET /api/v1/tasks/{project_id}/{task_key}` while the task has a `running`, `pausing`, `paused`, `chatting`, or `resume_requested` live session
- **THEN** the response includes `live_session` containing `run_id`, `status`, `provider`, `model`, `stage`, `conversation_id`, `interactive_supported`, `updated_at`, and `events_count`, without exposing host credential paths or raw secrets.

#### Scenario: Read-only token can inspect session events but cannot pause, message, or resume
- **WHEN** a client authenticated with a `read`-scoped token calls `GET /api/v1/runs/{run_id}/session` or `GET /api/v1/runs/{run_id}/session/events`
- **THEN** the API returns HTTP `200` with sanitized session metadata and ordered step events
- **AND** when the same `read`-scoped token calls `POST /api/v1/runs/{run_id}/session/pause`, `/message`, `/resume`, `/close`, or `/attach-command`, the API returns HTTP `403`.

#### Scenario: Pause request during a non-pausable stage returns conflict with stage details
- **WHEN** an operator sends `POST /api/v1/runs/{run_id}/session/pause` for a run whose session is already `closed`/`completed`, uses a non-interactive provider (`interactive_supported = false`), or is not in a pausable edit session
- **THEN** the API returns HTTP `409` with a clear error message and performs no container mutation.

#### Scenario: Attach command endpoint returns an isolated container resume invocation
- **WHEN** a desktop client with `control` scope requests `POST /api/v1/runs/{run_id}/session/attach-command` for a `paused` `agy` session
- **THEN** the API returns a structured argv/env descriptor for running interactive `agy --no-server --resume <conversation_id>` inside the isolated `autofixer-author` container over the session's mounted `workspace/` and `gemini/` directories, without exposing host shell injection or bypassing container isolation.

### Requirement: Task-level live session and pause controls in Web UI and Herdr Desktop Mod
Both the built-in Web UI (including Telegram Mini App) and the Herdr Desktop Mod SHALL provide task-level **«Сессия»** (inspect/enter live executor session) and **«Пауза»** (stop execution while keeping session alive) controls in the task detail bar whenever a task has a live or paused executor session, plus an inline full-panel Live Session view with live step streaming, direct chat composer, and resume/close actions.

#### Scenario: Entering a running task session from Web UI shows live stream and pause button
- **WHEN** an operator opens a running task in the Web UI and clicks **«Сессия»**
- **THEN** the Web UI opens an inline full-panel Live Session view showing the live stream of redacted executor steps/tool calls/responses and a **«Пауза»** button
- **AND** clicking **«Пауза»** pauses execution without terminating the session, transitions the session badge to `На паузе`, and enables the direct chat composer along with **«Продолжить задачу»**, **«Проверить и опубликовать»**, and **«Закрыть сессию»** controls.

#### Scenario: Operator chats with paused executor directly in Web UI and hands back to Autofixer
- **WHEN** an operator sends a message from the Web UI Live Session composer while the session is `paused`
- **THEN** the Web UI posts to `POST /api/v1/runs/{run_id}/session/message`, renders the operator message and streaming executor steps/reply in the same thread, and keeps the session `paused` for follow-up turns until the operator clicks **«Продолжить задачу»** or **«Проверить и опубликовать»**.

#### Scenario: Herdr Desktop Mod supports inline Live Session view and optional native agy terminal attach
- **WHEN** an operator opens a running or paused task in the Herdr Desktop Mod and clicks **«Сессия»** or **«Пауза»**
- **THEN** the Herdr mod invokes the same `/api/v1/runs/{run_id}/session*` Control API endpoints, renders the inline Live Session view (live steps, pause, chat, resume, close), and when the session is `paused` also offers a **«Терминал (agy)»** button that launches the container-isolated `agy --no-server --resume <conversation_id>` TUI via `hc run` inside the panel.

### Requirement: Operator visibility for infrastructure-deferred tasks and delivery retries
The Control Service API (`/api/v1/tasks`, `/api/v1/tasks/{project_id}/{task_key}`), Web UI, and Herdr desktop mod SHALL present infrastructure-deferred runs and pending delivery/post-merge retries clearly without misclassifying them as broken tasks requiring manual intervention.

#### Scenario: Infrastructure-deferred run displays as queued with plain outage reason
- **WHEN** a task's latest run has `status = "deferred_infra"` and `internal_tasks.stage = "ready"`
- **THEN** `resolve_effective_task_state` and `canonical_task_status` report `effective_status = "ready"`, `simple_status = "ready"`, `status_group = "queued"`, and `status_reason = "Ожидает сервис / VPN"` (never `needs_attention`)

#### Scenario: Deferred post-merge check surfaces clearly in delivery_status and UIs
- **WHEN** a merged run has a `post_merge_check` event with `state = "deferred"` and no failed prod check
- **THEN** `delivery_status.post_merge.status` is `"deferred"`, `delivery_status.badge` reflects waiting for the monitoring service (e.g. `"Прод ⏳ (сервис)"` with `badge_tone = "attention"`), and it is NOT counted as a prod regression failure in `count_post_merge_checks`

#### Scenario: Pending auto-merge after transient timeout surfaces retry state
- **WHEN** a `published` run passed `stage_verify` and had a transient `auto_merge` failure waiting for supervisor retry
- **THEN** `delivery_status.merge.status` is `"retrying"` and `delivery_status.badge` shows `"Ждёт автомерджа"` (tone `"attention"`) instead of a permanent failure badge

### Requirement: UI verification telemetry and screenshot surfacing in Control API, UI, and Telegram
The Control API, delivery status builder, Web UI, Herdr mod, and Telegram notifier SHALL surface browser UI verification state (`delivery_status.ui_verify`: `passed`, `failed`, `deferred`, `auth_expired`, `skipped`, `pending`, `none`) with concise badges (`UI ✓`, `UI ✗`, `UI ⏳`, `UI 🔑`), safe authenticated screenshot retrieval (`GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` with `read` scope), and Telegram screenshot delivery on UI failures.

#### Scenario: Delivery status reflects UI verification pass, failure, and expired auth states
- **WHEN** a run has `ui_stage_verify` or `ui_post_merge` events in SQLite
- **THEN** `GET /api/v1/tasks` and `GET /api/v1/tasks/{project_id}/{task_key}` populate `delivery_status.ui_verify` with status, summary, screenshots list, and phase (`staging` or `prod`), rendering `UI ✓`, `UI ✗`, `UI ⏳`, or `UI 🔑` in Web UI and Herdr without distorting server `post_merge_stats` failure counts

#### Scenario: Authorized client fetches a UI verification screenshot artifact
- **WHEN** a `read`-scoped client requests `GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` for a verified PNG/JPEG/WebP file inside `<state_dir>/ui-artifacts/<run_id>/`
- **THEN** the HTTP server serves the image with matching `Content-Type` (`image/png`, `image/jpeg`, or `image/webp`) and rejects traversal, symlinks, non-image extensions, or unauthenticated requests with HTTP `400`/`401`/`404`

#### Scenario: Telegram alert attaches failure screenshot when available
- **WHEN** a post-merge UI verification fails and produces a verified screenshot inside `<state_dir>/ui-artifacts/<run_id>/`
- **THEN** the Telegram notifier sends the screenshot via `sendPhoto` with the concise failure caption (falling back to text `sendMessage` if photo upload fails)
