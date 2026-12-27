# Design

## Context

See `proposal.md` for motivation and observed failure modes. The current codebase already provides:
- `StageController.run_agentic_investigate` (currently invoked only when `complexity == "high"` in `autofixer/workflows/engine.py`).
- `StageController.run_agentic_edit` with `seed_overlay`, `investigation`, and `PartialAgenticEditError` (progress carry-over across attempts).
- `IndependentReviewer.review` with primary + fallback tiers and read-only agentic review.
- `SupervisorEngine.sweep` with deterministic stale-run recovery, MCP consolidation, dependency unblocking, self-repair ticketing, and deduplicated notifications.

## Goals / Non-Goals

**Goals:**
- Replace monolithic 420s multi-repo edit sessions with a fast Phase 1 read-only mini-spec (`investigate`) + stepwise Phase 2 `apply` loop (1–4 short slices) + spec-checked `review`.
- Ensure reviewer failures never crash `autofixer-worker.service` or leave orphaned `running` runs.
- Decouple incident diagnosis from `WorkflowEngine` so failures in the engine itself are diagnosed cleanly and reported in plain Russian.
- Fix `count_recent_fingerprints` so resolved records do not exhaust `max_self_repair_per_day`.

**Non-Goals:**
- Writing OpenSpec markdown files into target repositories (the mini-spec lives strictly in memory and the SQLite event journal).
- Running subtasks in parallel across the same workspace (sequential slices over a shared overlay keep diffs deterministic and conflict-free).
- Changing SQLite schema tables (existing `events`, `runs`, `monitor_fingerprints`, and `runtime_flags` tables already hold all required state).

## Decisions

1. **Always-on Phase 1 investigation controlled by `ModelPolicy.investigate_first: bool = True`**
   - *Choice:* Run `run_agentic_investigate` before attempt 1 whenever `profile.models.agentic_executor` and `profile.models.investigate_first` are true, across all complexities (`low`, `medium`, `high`).
   - *Schema extension:* Extend `AGENTIC_INVESTIGATE_SCHEMA` in `autofixer/workflows/stages.py` with:
     - `needs_info: boolean` (allows clean early exit when a ticket cannot be acted on without user clarification),
     - `subtasks: array[string]` (0–4 short ordered edit slices, e.g. `["backend: ...", "client: ...", "tests: ..."]`).
   - *Alternative considered:* Triggering Phase 1 only for `medium`/`high`. Rejected because even `low`-classified tickets on large multi-repo setups waste full 420s attempts on discovery when `target_files` are unknown; a 30–90s read-only `low`-tier probe prevents expensive retries.

2. **Sequential stepwise Phase 2 apply over cumulative `seed_overlay`**
   - *Choice:* When `phase1_investigation["subtasks"]` has 2–4 items (and `last_agentic_patch` is not already populated from a prior `verify`/`review` rejection), attempt 1 executes each subtask sequentially via `run_agentic_edit(..., active_subtask=..., timeout_s=240)`, feeding the validated `patch.files_by_repo` of slice `i` into `seed_overlay` of slice `i+1`.
   - *Fallback on partial timeout:* If slice `k` times out with valid disk edits (`PartialAgenticEditError`), `last_agentic_patch` preserves slices `1..k`, and attempt 2 resumes directly from `last_agentic_patch` with the remaining slices in `history`.
   - *On `verify`/`review` rejection:* Subsequent attempts run a single focused fix pass over `last_agentic_patch` rather than re-running all subtasks from scratch.

3. **Resilient reviewer error capture in `WorkflowEngine` and `IndependentReviewer`**
   - *Choice:* In `IndependentReviewer.review`, collect `(tier.name, redacted_error)` for every failing tier and raise a single `RuntimeError`/`OSError` summarizing all failed tiers when none succeed. In `WorkflowEngine.execute`, wrap `self.reviewer.review(...)` in `try/except (OSError, ValueError, RejectedReply)`, preserve `last_agentic_patch = patch`, emit `review:rejected` with `{"error": ..., "model": "reviewer_failed"}`, append to `history`, and `continue` to the next attempt.

4. **Out-of-band `IncidentInvestigator` (`autofixer/workflows/investigator.py`)**
   - *Package & contract:* New module `autofixer/workflows/investigator.py` with `IncidentInvestigator(router, *, tier_name="...", log_reader=...)` and `diagnose(incident_bundle, report_language=...) -> IncidentDiagnosis`.
   - *Independence from `WorkflowEngine`:* Calls `router.invoke(...)` directly in single-shot JSON mode (no `agentic` workspace, no candidate container, no reviewer, timeout <= 60s). Input bundle contains strictly redacted `state.db` events, run metadata, and an optional bounded (<= 4 KiB) redacted tail of worker stderr/journal passed via an injectable `log_reader: Callable[[], str] | None`.
   - *Quota fix:* Update `StateStore.count_recent_fingerprints(project_id, since_iso, *, status="ticketed")` in `autofixer/observability/store.py` so only `status = 'ticketed'` counts toward `max_self_repair_per_day`.

5. **External `autofixer-self` profile upgrade**
   - *Choice:* Outside this repo (`~/.config/autofixer/profiles/personal/autofixer-self.toml`), set `low = medium = high = "agy-neon-high"`, `reviewer = "agy-opus-high"`, `reviewer_fallback = ["codex-astra-high"]`, `agentic_executor = true`, `agentic_reviewer = true`, and add `"tests/**/*.py"` to `edit_paths` while preserving all `forbidden_paths`.

## Risks / Trade-offs

- **[Risk] Extra Phase 1 call adds ~30–60s latency on trivial 1-file bugs** → Mitigation: Phase 1 runs on the cheap/fast `low` tier with a 180s cap and can be disabled per profile via `models.investigate_first = false`.
- **[Risk] Subtask splitting might over-fragment simple changes** → Mitigation: Prompt instructs returning `1` subtask (single focused edit pass) when changes fit cleanly in 1–3 files in one repo, and capping `subtasks` at 4 items.
- **[Risk] IncidentInvestigator LLM calls on every 3-minute supervisor sweep could waste tokens** → Mitigation: Gate investigator calls behind the existing fingerprint cooldown (`monitor_fingerprints` / `runtime_flags`), invoking at most once per unique failure signature or stale run per 24h window.
- **[Risk] Worker log tail could leak secrets into LLM prompt** → Mitigation: Run `redact_text(...)` and size-cap (4 KiB) inside `log_reader` and again inside `IncidentInvestigator` before building the prompt.
