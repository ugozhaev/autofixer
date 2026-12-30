# Design

## Context

See `proposal.md` for motivation and scope. `autofixer` runs as a set of local systemd user services (`autofixer-worker` and `autofixer-supervisor` oneshot timers, plus long-running `autofixer-control` and `autofixer-telegram`) sharing a SQLite WAL database (`~/.local/state/autofixer/state.db`), POSIX `flock` lease files (`leases/`), JSON receipts (`receipts/`), and per-ticket persistent workspaces (`tasks/<project>__<KEY>/`).

Today:
- `SupervisorEngine.sweep()` recovers dead `runs` rows via `LocalLease.is_held()`, but ignores `live_sessions`, does not move tracker cards back to the queue, and does not clean up orphaned containers or stale Git worktrees.
- `publish_multi_repo()` / `resume_publication()` leave receipt `status = "publishing"` after completion, and `resume_publication()` is never invoked at runtime.
- `LocalLease.acquire()` writes `.lease.json` directly via `write_text()`, and `save_json()` in `core/receipts.py` leaves a temp file behind on write failure.
- Neither worker, supervisor, nor `control/health.py` checks free disk space before writing.

## Goals / Non-Goals

**Goals:**
- Make reboot, `SIGKILL`/OOM, interrupted two-phase publication, and low-disk-space conditions self-healing or cleanly fail-closed using only existing local primitives (POSIX `flock`, SQLite WAL, durable outbox, JSON receipts, Docker CLI labels).
- Keep all changes small, composable, and testable offline in Docker without new external dependencies or schema migrations.

**Non-Goals:**
- Distributed coordination across multiple hosts (local POSIX flock remains the single-host lease mechanism).
- Automatic remote PR re-creation or force-pushing during two-phase local ref recovery.
- Modifying systemd unit files or container memory/CPU limits.

## Decisions

### 1. Bounded crash-requeue in `SupervisorEngine` (not in `poller`)
- **Choice:** Perform crash recovery (mark `runs` `failed`, fail dead `live_sessions`, optionally return tracker card to queue) inside `SupervisorEngine.sweep(apply=True)`.
- **Rationale:** The supervisor already owns periodic liveness checks (`is_run_active_fn` + 2-minute grace window) and already has access to `store`, `journal`, `profiles`, `trackers_by_board`, and `notify_fn`. Keeping recovery in one place avoids racing with the worker poll loop.
- **Safety cap:** Track crash requeues per `(project_id, task_key, task_version)` via an existing `flags` table key `supervisor:crash_requeue:{pid}:{tk}:{version}` (no SQLite schema migration). Allow up to `max_crash_requeues = 2` automatic returns to the queue; on the 3rd crash, move the card to `needs_attention` (`rework`) and send a deduplicated alert.
- **Board guard:** Fetch current board status via `tracker.get_task(tk)` first; only move the card if it is still in an active working column (`in_progress`, `in_review`, `fixing`, or profile's `tracker.in_progress`). If a human already moved it elsewhere, leave the board untouched.
- **Alternative considered:** Re-polling `В работе` cards in `MultiBoardPoller`. Rejected because it mixes normal polling with crash detection and risks double-claiming during transient lease probes.

### 2. Separate recovery rules for `live_sessions` statuses
- **Choice:**
  - `running` / `pausing`: guarded by worker task lease (`is_run_active_fn`) + 2-minute grace -> transition to `failed` (preserving `tasks/<project>__<KEY>/` workspace).
  - `chatting`: owned by `control` server (no task lease) -> recover to `paused` only after `stale_run_minutes` of inactivity.
  - `paused` / `resume_requested`: never touched by supervisor.
- **Control API escape hatch:** Inject an optional `is_lease_held_fn` into `ControlService` (defaulting to `LocalLease(state_dir / "leases").is_held` in `cli.py`). In `close_live_session()`, allow closing `running`/`pausing`/`chatting` when either the associated `runs` row is already terminal (`failed`/`completed`) or `is_lease_held_fn(board_id, task_key)` is `False`.
- **Workspace preservation on dead session cleanup:** When failing a dead `live_sessions` row inside supervisor, do NOT delete `tasks/<project>__<KEY>/workspace/` so the requeued run can reuse partial edits and session handoff. Only delete legacy `<state_dir>/sessions/<run_id>/` dirs if separate from `tasks/`.

### 3. Finalize receipt status and wire `resume_publication()` at runtime
- **Choice:**
  - In `publish_multi_repo()` and `resume_publication()` (`autofixer/vcs/publish.py`), write `status = "published"` to the receipt once all affected repo refs are updated.
  - Add a compact helper `recover_interrupted_publications(profiles, state_dir, lease_factory, journal)` called at the start of `_run_poll_cycle(..., apply=True)` (before claiming new tasks) and optionally from `SupervisorEngine.sweep(apply=True)`. For each profile whose `ReceiptStore` has `status == "publishing"`, acquire the task lease non-blockingly, run `resume_publication()`, emit a `publish_recovery` journal event, and close the lease.
- **Alternative considered:** Recovering receipts inside `WorkflowEngine.execute()`. Rejected because recovery must happen even if the task is no longer in the queue or before another task touches the same repository.

### 4. Atomic lease metadata, safe temp cleanup, and SQLite `busy_timeout`
- **Choice:**
  - Reuse `save_json()` from `autofixer/core/receipts.py` inside `LocalLease.acquire()` to write `*.lease.json` atomically (`NamedTemporaryFile` + `fsync` + `os.replace` + dir `fsync`).
  - Wrap `save_json()` temp-file writes in `try/except` to `unlink(tmp_name)` on failure so `ENOSPC` never leaks `.tmp` files.
  - In `LocalLease.acquire()` (when `previous is None`) and `LocalLease.owned()`, catch `json.JSONDecodeError` / `ValueError` on corrupted/empty `.lease.json` and treat it as missing metadata rather than crashing.
  - Set `sqlite3.connect(..., timeout=30.0)` and `PRAGMA busy_timeout=30000;` in `StateStore.__init__()`.

### 5. Lightweight disk-space guardrail & orphan cleanup
- **Choice:**
  - Add a small pure-stdlib helper `check_disk_space(state_dir, temp_dir=None, min_state_mb=None, min_temp_mb=None)` in `autofixer/core/budgets.py` using `shutil.disk_usage()`. Defaults: `1024 MB` for `state_dir` (env `AUTOFIXER_MIN_FREE_DISK_MB`), `min(512, min_state_mb)` for `temp_dir` (deduplicating when both reside on the same filesystem).
  - **Worker (`cli.py`):** Check before claiming/resuming. If low, log warning, record `summary["disk_low"]`, and return without claiming.
  - **Supervisor (`supervisor.py`):** Check at sweep start. If low, run cleanup (completed/expired `tasks/` + stale `/tmp/autofixer-*` dirs when no active lease is held) and re-check. If still low, emit a deduplicated alert via `notify_fn`; wrap SQLite flag reads/writes in `try/except sqlite3.OperationalError` so alerts still go out even when `state.db` cannot accept writes.
  - **Health monitor (`control/health.py`):** Add a read-only `disk` service check (`kind="storage"` or `kind="runner"`, using existing `ServiceKind` `"observability"` or adding `"storage"` cleanly — keep `ServiceKind` minimal by adding `"storage"` or reporting under `"runner"`? Adding `"storage"` to `ServiceKind` and `_KIND_ORDER` is 2 lines and clearer in UI/API).
  - **Orphan Docker containers & Git worktrees:**
    - Pass `--label autofixer.run_id=<run_id>` in `AuthorExecutor.build_compose_command()` and `DockerCandidateRunner.build_command()` when `run_id` is available.
    - When `SupervisorEngine` recovers a dead run, call an injectable `cleanup_containers_fn(run_id)` (defaulting to best-effort `docker ps -q --filter label=autofixer.run_id=<run_id>` + `docker rm -f`, 5s timeout, ignoring missing docker).
    - During `SupervisorEngine.sweep(apply=True)`, run best-effort `git worktree prune` on configured repos, and when zero active task leases are held, prune `/tmp/autofixer-*` / `/tmp/autofixer-cand-*` dirs older than 2 hours.

## Risks / Trade-offs

- **[Risk] False-positive requeue if a worker is running without a lease in custom/test setups** → Mitigation: Only auto-requeue when `is_run_active_fn` confirms the lease is not held (or after full `stale_run_minutes`), and only when the board card is still in an active working column.
- **[Risk] `docker rm -f` killing a container of a live run** → Mitigation: Only triggered for a specific `run_id` AFTER `LocalLease.is_held()` returned `False` AND the 2-minute dead-run grace window has elapsed.
- **[Risk] Alert spam if SQLite is unwritable during `ENOSPC`** → Mitigation: Supervisor timer runs every 3 minutes; in-process fallback only fires when disk is genuinely below threshold and SQLite `OperationalError` prevents flag persistence, which is an active critical incident that should surface until resolved.
- **[Risk] Deleting active `/tmp/autofixer-*` dirs during cleanup** → Mitigation: Only delete temp dirs older than 2 hours AND only when zero lease files are currently held across the `leases/` directory.
