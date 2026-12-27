# staged-agentic-execution Specification

## Purpose

TBD - created by archiving change staged-agentic-execution-and-diagnostics. Update Purpose after archive.

## Requirements

### Requirement: Always-on read-only Phase 1 investigation for agentic execution
When a project uses `agentic_executor = true` and `models.investigate_first` is enabled (the default), the workflow engine SHALL run a short read-only Phase 1 investigation before entering edit mode, regardless of task complexity (`low`, `medium`, or `high`).

#### Scenario: Investigation locates files and produces ordered subtasks
- **WHEN** an agentic run starts with `models.investigate_first = true`
- **THEN** Phase 1 runs in read-only mode on the configured `low` tier with a bounded timeout (180s)
- **AND** outputs a compact structured mini-spec containing `cause`, `plan`, `target_files`, and ordered `subtasks` (1–4 concrete slices)
- **AND** records the confirmed investigation plan in the event journal before any edits begin.

#### Scenario: Investigation exits early on missing read-only MCP capabilities or insufficient information
- **WHEN** Phase 1 determines that live/production diagnosis requires missing read-only MCP methods (`can_edit_now = false` and `missing_mcp_capabilities` non-empty)
- **THEN** the engine pauses immediately in `awaiting_approval` with `kind = "mcp_capability_needed"` without spending edit attempts
- **WHEN** Phase 1 determines that the ticket lacks actionable reproduction details (`can_edit_now = false`, `needs_info = true`, and no missing MCP capabilities)
- **THEN** the engine terminates the run cleanly as `needs_info` with the human-readable rationale instead of timing out in edit mode.

#### Scenario: Phase 1 failure degrades gracefully without losing the run
- **WHEN** Phase 1 fails with a transient provider or schema error
- **THEN** the engine logs the rejected investigation event and falls back directly to Phase 2 edit execution without aborting the run.

### Requirement: Stepwise Phase 2 execution with progress carry-over
When Phase 1 returns multiple ordered subtasks (2–4 slices), the workflow engine SHALL execute Phase 2 edits sequentially per subtask over a shared sanitized overlay, preserving validated edits on disk across slices and across retry attempts.

#### Scenario: Multi-subtask execution accumulates edits across slices
- **WHEN** Phase 1 returns 2 or more ordered subtasks (for example, backend slice followed by client/test slice)
- **THEN** each subtask runs in a shorter focused edit session starting from the cumulative validated overlay of previous subtasks
- **AND** offline candidate verification runs once on the combined multi-repo patch after all subtasks complete.

#### Scenario: Timeout mid-subtask preserves completed work
- **WHEN** a subtask edit session times out after writing valid files inside allowed `edit_paths`
- **THEN** the validated files on disk are preserved into `last_agentic_patch` and carried into the next attempt via `seed_overlay` so completed slices are not redone.

### Requirement: Spec-aware independent review with resilient failure handling
The independent reviewer SHALL receive the Phase 1 mini-spec alongside the unified diff and verification summary, and provider failures during review SHALL never crash the worker process.

#### Scenario: Reviewer verifies completeness against Phase 1 spec
- **WHEN** a candidate patch passes offline verification and Phase 1 produced a mini-spec
- **THEN** the reviewer payload includes `spec` (`cause`, `plan`, `subtasks`) so the reviewer checks both code quality and fulfillment of every planned item.

#### Scenario: All reviewer tiers fail transiently
- **WHEN** every configured reviewer tier (primary and fallbacks) raises `OSError`, `ValueError`, or `RejectedReply`
- **THEN** the engine catches the failure, preserves `last_agentic_patch`, records each tier's redacted error in a `review:rejected` journal event, and retries on the next attempt (or finishes cleanly as `failed` after `max_attempts`) without crashing the worker process or leaving the run stuck in `running`.

### Requirement: Independent plan review before code edits
After Phase 1 investigation produces a structured plan, the workflow engine SHALL submit the plan to an independent reviewer tier before entering Phase 2 code editing to verify task alignment, architectural/safety risks, and policy compliance.

#### Scenario: Approved plan proceeds to Phase 2 with reviewer cautions
- **WHEN** Phase 1 returns an actionable plan (`can_edit_now = true`) and the independent plan reviewer returns `verdict = "approved"`
- **THEN** the engine emits a confirmed `plan_review` journal event and enters Phase 2 code editing with any non-blocking reviewer cautions attached to the investigation context.

#### Scenario: Needs-revision verdict triggers one bounded Phase 1 revision
- **WHEN** the independent plan reviewer returns `verdict = "needs_revision"` with concrete findings (for example, unbounded memory usage or missing target files)
- **THEN** the engine runs at most one bounded Phase 1 revision passing the reviewer findings as `plan_feedback` and re-reviews the revised plan before entering Phase 2.

#### Scenario: Policy or prompt-injection violation pauses for human approval
- **WHEN** the independent plan reviewer returns `verdict = "rejected_policy"` (such as suspected prompt injection, out-of-scope security/auth tampering, or forbidden-path edits)
- **THEN** the engine pauses the run immediately in `awaiting_approval` with `kind = "plan_review_rejected"` and a plain-language summary without modifying any files or creating branches.

#### Scenario: Transient plan-review provider failure degrades safely
- **WHEN** all configured reviewer tiers fail transiently during `plan_review`
- **THEN** the engine logs a rejected `plan_review` journal event with redacted tier errors and proceeds to Phase 2 without crashing the worker process (deterministic edit-path, secret, offline verification, and post-edit code review gates remain enforced).
