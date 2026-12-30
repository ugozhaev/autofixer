# Proposal

## Why

When the host reboots, the worker process is killed (`SIGKILL`/OOM/crash), or disk space runs out mid-task, `autofixer` protects target Git repositories and SQLite integrity, but leaves the interrupted task stranded: the tracker card stays in a working column, orphaned `live_sessions` rows block re-claiming even after manual requeue, interrupted two-phase publications are never resumed automatically, lease metadata writes are non-atomic, and low disk space is never detected before claiming work. Fixing these gaps cleanly makes autonomous runs genuinely self-healing after unexpected outages without adding heavy infrastructure.

## What Changes

- **Supervisor crash recovery & bounded auto-requeue:** When `SupervisorEngine.sweep(apply=True)` detects a stale run whose OS lease is no longer held, it transitions any orphaned `live_sessions` row (`running`/`pausing`) to `failed` (preserving the task's persistent `workspace/`), recovers stuck `chatting` sessions back to `paused` after inactivity, and moves the tracker card from active working columns back to the queue up to a bounded retry limit (default 2 per task version) before escalating to `needs_attention` with a deduplicated alert.
- **Operator escape hatch for dead live sessions:** Allow `ControlService.close_live_session()` to close a `running`/`pausing`/`chatting` session when its underlying run is already terminal (`failed`/`completed`) or no live worker holds its task lease.
- **Wired two-phase publication recovery:** Mark multi-repo receipts `status = "published"` after all branch refs finish updating in `publish_multi_repo()` / `resume_publication()`, and invoke `resume_publication()` automatically on worker startup/supervisor recovery for any interrupted `"publishing"` receipt whose lease is free.
- **Atomic lease metadata & temp-file safety:** Persist `LocalLease` `.lease.json` files atomically via `save_json()`, unlink temp files on failed `save_json()` writes (e.g. `ENOSPC`), tolerate truncated/corrupted `.lease.json` when acquiring a fresh lease, and configure a 30s SQLite `busy_timeout`.
- **Low-disk-space guardrails & orphan cleanup:** Add a lightweight free-space check (`state_dir` and `/tmp`, env-configurable threshold) that stops the worker from claiming new tasks when disk is low, exposes disk status in service health, triggers safe cleanup + deduplicated alerting in the supervisor (even if SQLite writes fail), labels spawned `author`/`candidate` containers with `autofixer.run_id` so the supervisor can terminate orphaned containers of dead runs, and prunes stale `/tmp/autofixer-*` temp dirs and `git worktree prune` metadata.

## Capabilities

### New Capabilities
- `crash-resilience-and-recovery`: Automatic recovery of crashed worker runs, bounded board requeue, atomic lease durability, orphaned container/worktree cleanup, and fail-closed low-disk-space protection.

### Modified Capabilities
- `interactive-worker-sessions`: Orphaned `running`/`pausing`/`chatting` live session recovery when the owning worker or chat turn dies, plus operator close support for dead sessions.
- `multi-repo-vcs`: Receipt finalization (`status = "published"`) and automatic runtime invocation of `resume_publication()` for interrupted two-phase publications.

## Impact

- **Affected modules:**
  - `autofixer/workflows/supervisor.py` (stale run + `live_sessions` recovery, bounded board requeue, orphan container/worktree cleanup, low-disk cleanup & alert)
  - `autofixer/cli.py` (startup disk guardrail, `resume_publication` hook before claiming, lease probe wiring)
  - `autofixer/control/service.py` & `autofixer/control/health.py` (dead session close path, disk space health check)
  - `autofixer/core/lease.py`, `autofixer/core/receipts.py`, `autofixer/observability/store.py` (atomic lease JSON, `save_json` tmp cleanup, SQLite `busy_timeout`, disk-space helper)
  - `autofixer/vcs/publish.py` (`status = "published"` finalization in `publish_multi_repo` and `resume_publication`)
  - `autofixer/llm/executor.py`, `autofixer/runners/docker_runner.py`, `autofixer/workflows/engine.py`, `autofixer/workflows/stages.py` (`autofixer.run_id` Docker label propagation)
- **Deferred / out of scope:**
  - External distributed lock servers (etcd/Redis) or automatic remote PR creation replay for partially pushed branches beyond local ref recovery.
  - Modifying systemd unit files or host OS partitioning.
