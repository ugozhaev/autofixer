# Proposal

## Why

Large multi-repo agentic runs currently execute investigation and multi-file edits in a single monolithic 420-second session, causing repeated timeouts without saved edits on investigative or cross-repo tasks while uncaught reviewer provider failures crash the worker process and leave runs stuck in `running`. Meanwhile, the deterministic supervisor cannot diagnose worker crashes or recurring timeouts because it lacks log inspection, has no independent LLM diagnostic path outside `WorkflowEngine`, and counts already-resolved fingerprints against its daily self-repair quota.

## What Changes

- **Always-on Phase 1 read-only investigation & OpenSpec-style short stages (`staged-agentic-execution`):**
  - Run read-only Phase 1 investigation (`run_agentic_investigate`, short 180s budget on `low` tier) for all agentic runs (configurable via `models.investigate_first`, enabled by default for `agentic_executor = true`), producing a concise structured mini-spec (`cause`, `plan`, `target_files`, and ordered `subtasks`, or early exit via `missing_mcp_capabilities` / `needs_info`).
  - Execute Phase 2 edits stepwise per subtask when Phase 1 returns 2–4 subtasks (carrying disk edits forward via `seed_overlay` between subtasks so a timeout never discards completed slices), and run a single focused edit directly against `target_files` for single-slice fixes.
  - Pass the Phase 1 mini-spec (`cause`, `plan`, `subtasks`) into `IndependentReviewer.review(...)` so review verifies every spec item alongside code correctness and runtime compatibility.
  - Harden `WorkflowEngine` around `self.reviewer.review(...)` with `try/except (OSError, ValueError, RejectedReply)`, recording exact per-tier reviewer errors in the event journal and preserving `last_agentic_patch` so reviewer failures never crash the worker process or leave orphaned `running` runs.
- **Out-of-band incident diagnostics & supervisor quota fix (`incident-diagnostics`):**
  - Fix `StateStore.count_recent_fingerprints` / `SupervisorEngine` so the daily `max_self_repair_per_day` quota counts only `status = 'ticketed'` fingerprints rather than resolved rows.
  - Add an independent read-only `IncidentInvestigator` invoked by `SupervisorEngine` **outside `WorkflowEngine`** (single short LLM call over redacted `state.db` events, `stale_runs`, and optional redacted worker stderr/journal tail) so diagnostics stay operational even when `WorkflowEngine` itself is broken.
  - Route diagnosed engine incidents to concise operator alerts (Telegram) and richer `autofixer-self` tickets containing the suspected file, root cause, and failing stage, while keeping self-repair strictly isolated (never auto-deploying or restarting live services).
- **External self-repair profile upgrade (outside this repository):**
  - Update the operator's external `autofixer-self` profile to start on a strong agentic tier with cross-family reviewer fallback and allow `tests/**/*.py` in `edit_paths` while preserving all security `forbidden_paths`.

### Deferred / Out of Scope

- Automatic self-deployment or live service restarts after self-repair (prohibited by security invariants).
- Multi-agent parallel editing inside a single repository (subtasks remain sequential over the shared sanitized overlay to avoid merge conflicts).

## Capabilities

### New Capabilities
- `staged-agentic-execution`: Always-on read-only Phase 1 investigation producing a compact mini-spec and ordered subtasks, stepwise Phase 2 editing with progress carry-over, spec-aware review, and resilient reviewer error handling in `WorkflowEngine`.
- `incident-diagnostics`: Accurate ticketed-only self-repair quota counting and an out-of-band read-only `IncidentInvestigator` in `SupervisorEngine` analyzing recurring rejections, stale runs, and worker failures independently of `WorkflowEngine`.

### Modified Capabilities
- None (no existing main specs under `openspec/specs/` are modified).

## Impact

- `autofixer/core/models.py`, `autofixer/core/profiles.py`: optional `models.investigate_first` policy flag (default `true`).
- `autofixer/workflows/stages.py`, `autofixer/workflows/engine.py`, `autofixer/workflows/reviewer.py`: Phase 1 mini-spec (`subtasks` + `needs_info`), stepwise Phase 2 apply loop, spec-aware review prompt, and `try/except` around `reviewer.review`.
- `autofixer/observability/store.py`, `autofixer/workflows/supervisor.py`, `autofixer/workflows/investigator.py`, `autofixer/cli.py`: `ticketed`-only fingerprint counting, optional worker log reader, and out-of-band `IncidentInvestigator`.
- Tests in `tests/workflows/test_bugfix_engine.py` and `tests/workflows/test_supervisor.py` verified via Docker (`bash check.sh all`).
