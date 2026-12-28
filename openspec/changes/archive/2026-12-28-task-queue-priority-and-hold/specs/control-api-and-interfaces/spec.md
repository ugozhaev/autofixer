## ADDED Requirements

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
