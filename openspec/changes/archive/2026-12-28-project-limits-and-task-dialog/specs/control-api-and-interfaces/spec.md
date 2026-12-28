# Spec Delta

## ADDED Requirements

### Requirement: Runtime per-project budget and concurrency limit overrides
The Control API and budget manager SHALL allow `control`-scoped operators to override numeric project limits (`daily_cost_usd`, `daily_tokens`, `max_cost_usd_per_task`, `max_tokens_per_task`, `max_concurrency`) via `POST /api/v1/projects/{project_id}/limits` with `Idempotency-Key`, or reset them to profile defaults (`{"reset": true}`). Overrides SHALL be persisted in SQLite without mutating external profile files and SHALL never weaken non-numeric profile rules or global hard ceilings.

#### Scenario: Operator updates and resets project limits at runtime
- **WHEN** a `control`-scoped client sends `POST /api/v1/projects/proj-a/limits` with `{"daily_cost_usd": 35.0, "max_concurrency": 2}`
- **THEN** `BudgetManager` immediately enforces the updated limits across control and worker checks, `GET /api/v1/projects/proj-a` reports the effective `budgets`, baseline `default_budgets`, and `limits_overridden: true`, and a subsequent `{"reset": true}` restores the profile defaults

#### Scenario: Invalid or unauthorized limit changes are rejected
- **WHEN** a `read`-scoped client calls `POST /api/v1/projects/proj-a/limits` or a `control`-scoped client sends negative/zero/non-numeric limits or unknown profile fields such as `edit_paths`
- **THEN** the API returns HTTP `403` for insufficient scope or HTTP `400` for invalid/disallowed fields without altering active limits

### Requirement: Per-task dialog for additional information, requeue, and read-only AI Q&A
The Control API SHALL expose `GET /api/v1/tasks/{project_id}/{task_key}/messages` (`read` scope) and `POST /api/v1/tasks/{project_id}/{task_key}/messages` (`control` scope, `Idempotency-Key`) supporting modes `chat`, `note`, and `note_and_requeue`. All stored messages SHALL reject raw secrets and redact PII; persisted operator notes SHALL be injected into subsequent workflow executions for that task.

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
The Control API and poller SHALL synchronize live tracker `board_status` (during board polls and via `POST /api/v1/tasks/{project_id}/{task_key}/sync`) and compute each task's `effective_status` and `status_group` (`active`, `queued`, `attention`, `problem`, `done`) separately from its raw `last_run_status`, using live `board_status`, pending approvals, and current effective budget headroom.

#### Scenario: Externally closed task leaves the problem bucket automatically
- **WHEN** a task's last local run status is `failed` and an external agent or developer moves the ticket on the tracker to `DONE` or `closed`
- **THEN** the next poll cycle or `POST /api/v1/tasks/proj-a/TASK-1/sync` records the live `board_status`, sets `effective_status` to `closed_externally` and `status_group` to `done`, while preserving `last_run_status: "failed"` for auditability

#### Scenario: Budget-exhausted task moves to queued as soon as limits are raised
- **WHEN** a task's last local run status is `budget_exhausted`, its live `board_status` is the project's `todo` column, and an operator raises the project's daily budget limit above current daily spend
- **THEN** `GET /api/v1/tasks` immediately reports `effective_status: "queued"` and `status_group: "queued"` (moving it out of `problem`) while keeping `last_run_status: "budget_exhausted"` in task details

#### Scenario: Requeued task in todo column reflects queued state instead of stale failure
- **WHEN** a previously `failed` or `needs_info` task is moved back to the tracker's `todo` column externally or via `note_and_requeue`
- **THEN** after sync `GET /api/v1/tasks` reports `effective_status: "queued"` and `status_group: "queued"` until a worker claims and starts a new run

### Requirement: Multi-dimensional cost analytics by model, task, project, and day
The budget ledger and Control API SHALL record `model`, `provider`, `tier`, `stage`, `input_tokens`, and `output_tokens` on each LLM usage entry and expose `GET /api/v1/costs` (`read` scope, supporting `period=today|7d|30d|all` and optional `project_id`). The endpoint SHALL return aggregate totals and cost/token/call breakdowns by model, by task, by project, and by day, labeling historical rows without model attribution honestly as legacy.

#### Scenario: Cost analytics breaks down spend by model, task, and project
- **WHEN** multiple LLM invocations occur across two models, two tasks, and two projects and a `read`-scoped client requests `GET /api/v1/costs?period=7d`
- **THEN** the response returns exact totals alongside `by_model`, `by_task`, `by_project`, and `by_day` lists sorted by descending cost, and filtering with `project_id=proj-a` scopes totals and all breakdowns strictly to `proj-a`

#### Scenario: Legacy usage rows without model tags are preserved transparently
- **WHEN** `budget_usage` contains historical rows with an empty `model` column
- **THEN** `GET /api/v1/costs` includes their cost and tokens in totals and project/task/day breakdowns and groups them under an explicit legacy bucket in `by_model`

### Requirement: Limit editor, task/project dialogs, and cost analytics tab in Web UI and Herdr mod
Both the built-in Web UI and the Herdr desktop mod SHALL expose three separated tabs (**Tasks**, **Projects**, **Costs**), providing a per-project limit editor and project dialog in **Projects**, a task dialog and live `board_status` with manual sync in **Tasks**, and period/project-filtered spending breakdowns by model, task, and project in **Costs**.

#### Scenario: Operator navigates dialogs and cost breakdowns in Herdr and Web UI
- **WHEN** an operator opens the Limits or Dialog modal on a project, opens the Dialog modal on a task, or switches to the Costs tab and selects the Models/Tasks/Projects breakdown
- **THEN** the Herdr mod renders focused modal overlays with native inputs and a compact Costs breakdown tab, and the Web UI renders modal dialogs and multi-dimensional cost tables with share bars without losing tab or selection state
