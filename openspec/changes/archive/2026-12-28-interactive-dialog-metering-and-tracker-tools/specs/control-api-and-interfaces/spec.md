## ADDED Requirements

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
