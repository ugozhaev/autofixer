# crash-resilience-and-recovery Specification

## Purpose

Ensures autonomous tasks recover cleanly after host reboots, unexpected worker exits, interrupted publications, and low-disk-space conditions without manual database edits or silent infinite retry loops.

## Requirements

### Requirement: Bounded board requeue for crashed worker runs
When the supervisor detects an in-flight run (`running`, `in_progress`, `in_review`, or `fixing`) whose worker lease is absent past the grace window, it SHALL mark the run `failed` and inspect the tracker card. If the card is still in an active working column, the supervisor SHALL return it to the queue up to a bounded limit per task version (default 2) while preserving the task workspace, or escalate to `needs_attention` with an alert once the limit is reached.

#### Scenario: Crashed run is automatically returned to the queue
- **WHEN** a worker process exits unexpectedly while a task card is in an active working column and no live process holds the task lease past the grace window
- **THEN** the supervisor marks the run `failed`, transitions the card back to the queue column via the durable tracker outbox, posts a short recovery comment, and preserves the persistent task workspace on disk

#### Scenario: Repeated crashes escalate to needs attention instead of looping forever
- **WHEN** the same task version has already been automatically requeued for crashes up to the configured crash-requeue limit and crashes again
- **THEN** the supervisor moves the card to `needs_attention` (or configured rework column), posts a summary explaining repeated crashes, and emits a deduplicated operator alert

#### Scenario: Manually moved card is not overwritten by crash recovery
- **WHEN** a run died without holding a lease, but a human has already moved the tracker card to `done`, `deferred`, `ready_to_merge`, or the queue column
- **THEN** the supervisor marks the run `failed` in local state without overriding the card's board column

### Requirement: Atomic lease metadata and crash-safe persistence
Task lease metadata files SHALL be written atomically via temp-file fsync and rename, and temporary files created during atomic JSON writes SHALL be removed if writing fails (such as on `ENOSPC`). Acquiring a fresh task lease without a `previous` epoch SHALL tolerate a truncated or corrupted `.lease.json` metadata file rather than failing permanently.

#### Scenario: Corrupted lease metadata does not permanently wedge a task
- **WHEN** an existing `.lease.json` file is empty or contains truncated JSON after an abrupt power loss or disk-full error
- **THEN** acquiring a fresh lease succeeds, rewrites valid metadata atomically, and `owned()` returns `false` on malformed metadata instead of raising a JSON parse error

#### Scenario: Failed atomic JSON write cleans up its temporary file
- **WHEN** persisting a receipt or lease metadata file fails mid-write due to an `OSError`
- **THEN** no orphaned temporary file is left behind in the target directory

### Requirement: Fail-closed low-disk-space guardrail and alerting
Before claiming new tasks or resuming paused sessions, the worker SHALL verify free disk space on the state directory and system temp directory against a configurable minimum threshold (default 1024 MB / 512 MB). The supervisor SHALL monitor free disk space, run safe cleanup of eligible stale workspaces and temp directories when low, report disk status in service health, and alert operators even if SQLite writes fail.

#### Scenario: Worker refuses to claim tasks when disk space is below threshold
- **WHEN** free disk space on the state directory or temporary directory drops below the configured threshold
- **THEN** the worker skips claiming new tasks, logs a clear low-disk warning, and exits cleanly without mutating tracker cards

#### Scenario: Supervisor runs safe cleanup and alerts when disk space is low
- **WHEN** a supervisor sweep detects low free disk space on the state directory or temporary directory
- **THEN** it cleans up completed or expired task workspaces and stale temporary directories, and emits an operator alert if free space remains below threshold even when SQLite writes fail with `OperationalError`

### Requirement: Cleanup of orphaned containers, temp directories, and stale Git worktrees
Spawned `author` and `candidate` Docker containers SHALL carry a run-identifying label (`autofixer.run_id`). When the supervisor recovers a dead run whose lease is confirmed absent past the grace window, it SHALL issue a best-effort removal of any lingering containers carrying that `run_id` label, and during sweeps SHALL prune stale Git worktree metadata and expired orphaned temporary directories when no live worker holds a lease.

#### Scenario: Dead run terminates its orphaned container
- **WHEN** the supervisor recovers a stale run whose worker lease is no longer held
- **THEN** it performs a best-effort lookup and forced removal of Docker containers labeled with that exact dead `run_id` without affecting containers of live runs

#### Scenario: Stale Git worktrees and orphaned temp dirs are pruned safely
- **WHEN** the supervisor runs with no active task leases held
- **THEN** it removes expired `autofixer-*` temporary directories older than the orphan TTL and runs `git worktree prune` on configured repositories

### Requirement: Resilient shared-board classification during worker poll cycles
When classifying an unbound task on a shared board in the worker poll cycle, transient provider, container, or network errors (such as HTTP timeouts or non-zero author container exits) SHALL NOT crash the worker process or prevent processing of subsequent already-bound tasks in the queue.

#### Scenario: Transient classifier timeout skips only the failing candidate
- **WHEN** `classifier.classify()` raises `OSError` or `TimeoutError` for one unbound candidate on a shared board while another already-bound task is runnable in the queue
- **THEN** the worker records a warning/rejected `classify` event for the failing candidate, leaves its internal stage unchanged for retry on a future cycle, and continues processing the next runnable candidate without exiting non-zero
