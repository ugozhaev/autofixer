# Tasks

## 1. Echelon 1: Atomic Persistence, Leases, SQLite Durability & Publication Receipts

- [x] 1.1 Make `save_json()` in `autofixer/core/receipts.py` unlink its temporary file if writing/fsyncing fails, make `LocalLease.acquire()` in `autofixer/core/lease.py` write `.lease.json` atomically via `save_json()` and tolerate corrupted/empty `.lease.json` when acquiring a fresh lease or checking `owned()`, and add `timeout=30.0` + `PRAGMA busy_timeout=30000` in `StateStore.__init__()` (`autofixer/observability/store.py`). Verify with unit tests in `tests/core/test_lease_and_budgets.py`.
- [x] 1.2 Finalize two-phase receipts to `status = "published"` upon completion in `publish_multi_repo()` and `resume_publication()` (`autofixer/vcs/publish.py`), add a `recover_interrupted_publications()` helper and wire it into worker startup (`_run_poll_cycle` with `apply=True` in `autofixer/cli.py`) and supervisor sweeps (`autofixer/workflows/supervisor.py`). Verify with unit tests in `tests/vcs/test_multi_repo_vcs.py` and `tests/workflows/test_supervisor.py`.

## 2. Echelon 2: Orphaned Live Sessions & Bounded Crash Recovery

- [x] 2.1 Extend `SupervisorEngine.sweep()` (`autofixer/workflows/supervisor.py`) so dead runs with no active lease past the grace window also transition orphaned `running`/`pausing` `live_sessions` rows to `failed` (preserving persistent `tasks/<project>__<KEY>/` workspaces), recover stuck `chatting` sessions back to `paused` after `stale_run_minutes`, leave `paused`/`resume_requested` untouched, and return tracker cards still in active working columns back to the queue up to `max_crash_requeues` (default 2 per task version) before escalating to `needs_attention` with a deduplicated alert. Verify with unit tests in `tests/workflows/test_supervisor.py`.
- [x] 2.2 Allow `ControlService.close_live_session()` (`autofixer/control/service.py`) to close `running`/`pausing`/`chatting` sessions when the underlying run is already terminal or the task lease is confirmed not held (wiring `is_lease_held_fn` from `LocalLease` in `autofixer/cli.py`). Verify with unit tests in `tests/control/test_live_sessions_api.py`.

## 3. Echelon 3: Disk Guardrails, Container Labels & Orphan Cleanup

- [x] 3.1 Add `check_disk_space()` in `autofixer/core/budgets.py`, wire a fail-closed pre-claim check into `_run_poll_cycle(..., apply=True)` (`autofixer/cli.py`), add low-disk cleanup + `OperationalError`-safe alerting in `SupervisorEngine.sweep()`, and expose a read-only `disk` health entry in `autofixer/control/health.py`. Verify with unit tests in `tests/core/test_lease_and_budgets.py`, `tests/workflows/test_supervisor.py`, and `tests/control/test_service_health.py`.
- [x] 3.2 Propagate `autofixer.run_id` Docker labels in `AuthorExecutor` (`autofixer/llm/executor.py`, `autofixer/workflows/stages.py`, `autofixer/workflows/engine.py`) and `DockerCandidateRunner` (`autofixer/runners/docker_runner.py`), and add best-effort dead-run container removal, `git worktree prune`, and expired `/tmp/autofixer-*` cleanup (only when no active leases are held) in `SupervisorEngine.sweep()`. Verify with unit tests in `tests/runners/test_docker_runner.py`, `tests/llm/test_llm_router_and_vpn.py`, and `tests/workflows/test_supervisor.py`.

## 4. Final Verification & State Sync

- [x] 4.1 Run the full Docker test suite (`bash check.sh all`) and update `STATE.md` (<= 100 lines) once all checks are green.

## Workflow follow-up

- Archive the completed change via `openspec archive crash-resilience-and-recovery --yes` after `bash check.sh all` is green and all tasks are checked.
