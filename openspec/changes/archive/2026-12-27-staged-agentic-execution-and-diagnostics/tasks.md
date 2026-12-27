# Tasks

## 1. Echelon 1 — Staged Agentic Execution & Reviewer Resilience

- [x] 1.1 Add `models.investigate_first: bool = True` to `autofixer/core/models.py` and `autofixer/core/profiles.py`, extend `AGENTIC_INVESTIGATE_SCHEMA` in `autofixer/workflows/stages.py` with `needs_info` and `subtasks` (0–4 slices), and add `active_subtask` + configurable `timeout_s` support to `run_agentic_edit`; verify with `mypy` and existing unit tests in Docker.
- [x] 1.2 Update `autofixer/workflows/engine.py` to run Phase 1 read-only investigation for all complexities when `agentic_executor` and `investigate_first` are enabled (exiting cleanly on `missing_mcp_capabilities` or `needs_info`), execute 2–4 subtasks sequentially over cumulative `seed_overlay` with partial-edit preservation on timeout, pass the Phase 1 mini-spec to `IndependentReviewer.review(...)`, and wrap `self.reviewer.review(...)` in `try/except (OSError, ValueError, RejectedReply)` with per-tier error aggregation in `autofixer/workflows/reviewer.py`; add unit tests in `tests/workflows/test_bugfix_engine.py` covering stepwise subtask carry-over, Phase 1 `needs_info` exit, spec-aware review, and reviewer provider crash recovery, and verify with `bash check.sh all`.

## 2. Echelon 2 — Out-of-Band Incident Diagnostics & Supervisor Quota Fix

- [x] 2.1 Update `StateStore.count_recent_fingerprints` in `autofixer/observability/store.py` to count only `status = 'ticketed'` fingerprints by default so resolved entries do not exhaust `max_self_repair_per_day`, and verify with unit tests in `tests/workflows/test_supervisor.py`.
- [x] 2.2 Implement `IncidentInvestigator` in `autofixer/workflows/investigator.py` (single short read-only LLM call outside `WorkflowEngine` over redacted `state.db` events, `stale_runs`, and optional bounded redacted worker log tail) and wire it into `SupervisorEngine` (`autofixer/workflows/supervisor.py`) and `autofixer/cli.py` (including safe `journalctl` tail reader for `autofixer-worker.service` with `redact_text`), routing diagnosed engine bugs to enriched self-repair tickets + Telegram alerts and operational issues to alerts only; add unit tests in `tests/workflows/test_supervisor.py` verifying quota counting, out-of-band diagnosis, redaction, and graceful degradation when the LLM fails, and verify with `bash check.sh all`.

## 3. Echelon 3 — External Self-Repair Profile Upgrade & Full Verification

- [x] 3.1 Update external `~/.config/autofixer/profiles/personal/autofixer-self.toml` to start on strong agentic tier (`agy-neon-high`, `agentic_executor = true`, `agentic_reviewer = true`, `reviewer = "agy-opus-high"`, `reviewer_fallback = ["codex-astra-high"]`) and allow `tests/**/*.py` in `edit_paths` while preserving all `forbidden_paths`; validate via `autofixer validate-profile`.
- [x] 3.2 Run full `mypy --ignore-missing-imports autofixer` and Docker `bash check.sh all` (including `test_repo_hygiene.py`), and update `STATE.md`.
