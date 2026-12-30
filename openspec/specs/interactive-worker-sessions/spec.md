# interactive-worker-sessions Specification

## Purpose

TBD - created by archiving change interactive-worker-sessions. Update Purpose after archive.

## Requirements

### Requirement: Persistent per-run worker session storage and live redacted event streaming
When an `agy` agentic edit stage runs, the platform SHALL persist session state (`workspace/`, `gemini/` mounted to `/tmp/.gemini:rw`, `ctl/` mounted to `/run/session-ctl:rw`, and `events.jsonl`) under `<state_dir>/sessions/<run_id>/` (mode `0700`) and record a `live_sessions` row in `state.db`. The executor SHALL capture `conversation_id` on `init` and append redacted step/tool/agent events to `events.jsonl` in real time.

#### Scenario: Live session is registered and streams steps while running
- **WHEN** the worker starts an `agy` agentic edit attempt for a task
- **THEN** a `live_sessions` row is persisted with `status = "running"`, `provider = "agy"`, `interactive_supported = true`, and the captured `conversation_id` as soon as `init` arrives
- **AND** sanitized `step_update` entries (agent text deltas, tool invocations, tool completions) are appended to `events.jsonl` without waiting for the edit attempt to finish.

#### Scenario: Sensitive strings in agent output are redacted before persistence
- **WHEN** an `agy` stream event contains a secret-like token or PII string
- **THEN** the event written to `events.jsonl` and broadcast to clients has secrets and PII redacted before leaving the executor.

#### Scenario: Non-agy providers report non-interactive capability cleanly
- **WHEN** a task runs on a non-`agy` worker tier (such as `dsh`, `codex`, `claude`, or HTTP OpenAI-compatible provider)
- **THEN** the platform does not fail execution and reports `interactive_supported = false` for that run's session metadata.

### Requirement: Non-destructive mid-turn pause preserving executor session and workspace
An operator SHALL be able to pause an active `agy` edit execution without terminating the executor's conversation or discarding its `/workspace` edits. Writing a pause signal into the session control directory SHALL cause the executor wrapper to deliver `SIGINT` to the `agy` subprocess, cleanly interrupt the in-flight turn, preserve `workspace/` and `gemini/` on disk, save a patch checkpoint, and release the worker process and concurrency slot.

#### Scenario: Pausing mid-turn interrupts agy cleanly and preserves full session state
- **WHEN** an operator triggers pause on a `running` `agy` edit session while a tool call or reasoning turn is active
- **THEN** `AgyProvider` detects the pause signal, sends `SIGINT` to the `agy` child process, records token usage for the interrupted turn, and raises `SessionPausedError`
- **AND** the workflow engine preserves `<state_dir>/sessions/<run_id>/workspace` and `gemini/`, persists any valid on-disk edits as a patch checkpoint, updates `live_sessions.status = "paused"` and `runs.status = "paused"`, and exits the run cleanly without consuming retry attempts or failing the task.

#### Scenario: Paused session does not move the board ticket to rework or block other tasks
- **WHEN** a run transitions to `paused` due to an interactive session pause
- **THEN** the worker does NOT transition the board ticket to `rework` and does NOT post a failure comment to the tracker
- **AND** the worker releases its concurrency slot and lease so other queued tasks continue executing on subsequent poll cycles
- **AND** subsequent board polls skip re-claiming the paused task while its live session remains `running`, `pausing`, `paused`, or `chatting`.

### Requirement: Direct operator conversation on a paused executor session
While a live session is `paused`, an authorized operator SHALL be able to send messages directly to the task's actual executor (`agy --no-server --resume <conversation_id>`) running inside an isolated `autofixer-author` container mounted onto the exact same `workspace/` and `gemini/` directories, with identical sandbox/MCP policies, per-session single-turn serialization, live event streaming, and budget metering.

#### Scenario: Operator sends a message to the paused executor and receives a contextual reply
- **WHEN** an operator submits a message to a `paused` session
- **THEN** the service acquires the per-session turn lock (transitioning status `paused -> chatting`), launches an isolated `autofixer-author` container with `--resume <conversation_id>` mounted to the session's `workspace/` and `gemini/` directories, streams redacted step updates and the assistant reply into `events.jsonl`, records token and cost usage under the same `run_id`, and returns the session to `paused` upon turn completion.

#### Scenario: Concurrent message while a turn is already active is rejected
- **WHEN** a second message or resume request arrives while the session status is `chatting` or `running`
- **THEN** the service rejects the request with a conflict error (`409`) without corrupting the conversation database or launching a duplicate container.

#### Scenario: Interactive turns enforce the same container and shell security invariants
- **WHEN** an operator-prompted turn inside a paused session attempts to run a disallowed shell command (such as reading `/run`, `/etc`, `env`, or `curl`) or disallowed MCP tool
- **THEN** `AgyProvider` rejects the turn fail-closed, preserves the session in `paused` state with the redacted rejection error logged, and never leaks container credentials.

#### Scenario: Secret-bearing operator message is rejected on ingress
- **WHEN** an operator attempts to send a message containing raw credentials or private keys to the paused executor
- **THEN** the Control Service rejects the request before invoking any container or writing to `events.jsonl`.

### Requirement: Resuming autonomous workflow or closing a paused session
An operator SHALL be able to either hand a paused session back to the autonomous workflow (`continue` or `verify_now`) or explicitly close and clean up a paused, failed, resume-requested, or confirmed-dead session.

#### Scenario: Resuming in continue mode finishes editing in the same conversation before verify and publish
- **WHEN** an operator triggers resume with `mode = "continue"` (and optional final instruction) on a `paused` session
- **THEN** the session transitions to `resume_requested` and the worker prioritizes resuming that session on the next cycle, runs `agy --resume <conversation_id>` over the preserved `workspace/` and `gemini/` directories, and proceeds through `verify -> review -> publish -> auto_merge` and tracker board updates as normal.

#### Scenario: Resuming in verify_now mode skips extra edit turns and validates current workspace directly
- **WHEN** an operator triggers resume with `mode = "verify_now"` on a `paused` session that has valid on-disk edits in `workspace/`
- **THEN** the worker collects the validated multi-repo `PatchSet` directly from the preserved `workspace/` against the session's recorded base commits and executes `verify -> review -> publish -> auto_merge` without running an additional edit turn.

#### Scenario: Closing a paused session cleans up session artifacts deterministically
- **WHEN** an operator triggers close on a `paused` session (or a resumed run reaches a terminal status `published`, `merged`, `failed`, or `completed`)
- **THEN** the platform marks `live_sessions.status = "closed"` (or `"completed"`), removes `<state_dir>/sessions/<run_id>/gemini` and `workspace/` so copied auth files and temporary workspaces do not accumulate on disk, and records an audit event in the journal.

#### Scenario: Closing a confirmed-dead running session succeeds via Control API
- **WHEN** an operator triggers close on a `live_sessions` row stuck in `running`, `pausing`, or `chatting` whose underlying run is already terminal (`failed`/`completed`) or whose task lease is confirmed not held
- **THEN** the Control Service transitions the session to `closed` and records an audit event without requiring a live worker to acknowledge a pause signal

### Requirement: Orphaned live session recovery on worker or control crash
When a worker or control process exits unexpectedly without closing its `live_sessions` row, the supervisor SHALL recover orphaned sessions so tasks are not permanently blocked. Active worker sessions (`running`/`pausing`) with no live lease past the grace window SHALL transition to `failed` while preserving the task workspace; stuck `chatting` sessions past the stale threshold SHALL return to `paused`; `paused` and `resume_requested` sessions SHALL NOT be modified.

#### Scenario: Dead running live session is transitioned to failed by supervisor
- **WHEN** a worker exits unexpectedly leaving a `live_sessions` row in `running` or `pausing` and no live process holds the task lease past the grace window
- **THEN** the supervisor transitions that `live_sessions` row to `failed` with the recovery reason while preserving the task's `workspace/` directory so a subsequent run can continue

#### Scenario: Stuck chatting session recovers to paused after inactivity
- **WHEN** a `live_sessions` row remains in `chatting` past the stale inactivity threshold after a control server restart
- **THEN** the supervisor returns the session to `paused` so the operator can resume or close it

#### Scenario: Intentionally paused session is untouched by supervisor recovery
- **WHEN** a `live_sessions` row is in `paused` or `resume_requested` with no active worker lease
- **THEN** the supervisor does not fail or close the session
