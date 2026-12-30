# Spec Delta

## ADDED Requirements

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

## MODIFIED Requirements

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
