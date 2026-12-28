# Spec Delta: staged-agentic-execution

## MODIFIED Requirements

### Requirement: Always-on read-only Phase 1 investigation for agentic execution
When a project uses `agentic_executor = true`, the workflow engine SHALL default to a streamlined single-session `work -> verify -> fix -> review` loop without cold restarts across Phase 1 and subtasks. A separate read-only Phase 1 investigation SHALL run only when explicitly opted in via `models.investigate_first = true` (default `false`).

#### Scenario: Streamlined default enters agentic work session directly
- **WHEN** an agentic run starts with default `models.investigate_first = false`
- **THEN** the engine skips separate Phase 1 investigation and `TicketAuditor` LLM calls and runs a single agentic edit session over `/workspace` before offline verification and diff review.

#### Scenario: Investigation locates files and produces ordered subtasks
- **WHEN** an agentic run starts with explicit `models.investigate_first = true`
- **THEN** Phase 1 runs in read-only mode, outputs a compact structured mini-spec (`cause`, `plan`, `target_files`, `subtasks`), and records the confirmed plan before editing.

#### Scenario: Investigation exits early on missing read-only MCP capabilities or insufficient information
- **WHEN** opt-in Phase 1 determines that diagnosis requires missing read-only MCP capabilities or lacks actionable details
- **THEN** the engine records the gap or terminates cleanly as `needs_info` without wasting edit attempts.

#### Scenario: Phase 1 failure degrades gracefully without losing the run
- **WHEN** opt-in Phase 1 fails with a transient provider or schema error
- **THEN** the engine logs the rejected investigation event and falls back directly to direct edit execution without aborting the run.

### Requirement: Independent plan review before code edits
Pre-edit independent plan review SHALL be opt-in (`models.plan_review = true`, default `false`) and SHALL run only when both `models.investigate_first = true` and `models.plan_review = true`. When disabled, verification relies on offline candidate checks and post-edit diff review.

#### Scenario: Plan review is skipped by default
- **WHEN** a run executes with default `models.plan_review = false`
- **THEN** the engine does not invoke a pre-edit plan reviewer container and never pauses in `plan_review_rejected`.

#### Scenario: Approved plan proceeds to Phase 2 with reviewer cautions
- **WHEN** opt-in plan review returns `verdict = "approved"`
- **THEN** the engine records the confirmed `plan_review` event and proceeds to editing with any non-blocking cautions attached.

#### Scenario: Needs-revision verdict triggers one bounded Phase 1 revision
- **WHEN** opt-in plan review returns `verdict = "needs_revision"`
- **THEN** the engine runs at most one bounded Phase 1 revision passing the findings as `plan_feedback` before editing.

#### Scenario: Policy or prompt-injection violation pauses for human approval
- **WHEN** opt-in plan review returns `verdict = "rejected_policy"` and `skip_intermediate_approvals = false`
- **THEN** the engine pauses in `awaiting_approval` (`kind = "plan_review_rejected"`) without modifying files.

#### Scenario: Transient plan-review provider failure degrades safely
- **WHEN** opt-in plan review fails transiently across reviewer tiers
- **THEN** the engine records the error and proceeds safely to editing without crashing the worker.

## ADDED Requirements

### Requirement: Diff-first edit salvage on malformed or empty final responses
In agentic edit mode, validated on-disk `/workspace` edits inside allowed `edit_paths` SHALL be the primary session artifact. On non-security `RejectedReply` errors (malformed JSON, unexpected keys, empty final reply), the stage controller SHALL salvage the disk diff and synthesize a summary instead of discarding edits.

#### Scenario: Malformed JSON reply salvages valid workspace edits
- **WHEN** an agent writes valid edits in `/workspace` and emits malformed JSON or unexpected schema keys
- **THEN** `run_agentic_edit` collects the validated `PatchSet` from disk, synthesizes a summary via the fast tier or fallback, records token usage, and continues to verification.

#### Scenario: Timeout or worker interruption checkpoints partial edits
- **WHEN** an edit session times out after writing valid files in `/workspace`
- **THEN** the validated partial `PatchSet` is persisted as a checkpoint overlay so the next attempt resumes without redoing completed edits.

### Requirement: Resilient agentic shell audit without false-positive rejections
The agentic CLI provider (`AgyProvider`) SHALL block sensitive host/auth paths and network or mutating binaries without rejecting benign workspace search commands due to `shlex` quoting edge cases, multiline loops, quoted regexes, or read-only workspace subshells.

#### Scenario: Multiline search and loop inside workspace is accepted
- **WHEN** the agent runs a multiline `for` loop, `grep -rnE` with complex quotes, or `find /workspace/... | sort` inside the isolated `author` container
- **THEN** `AgyProvider` accepts the command instead of throwing `disallowed shell command`.

#### Scenario: Access to auth mounts or exfiltration binaries remains strictly blocked
- **WHEN** a shell command references `/run/agy-auth`, `/etc/passwd`, `/proc/`, `env`, `curl`, `wget`, `git`, or `rm`
- **THEN** `AgyProvider` rejects the run fail-closed and never accepts edits from that session.

### Requirement: Autonomous execution without routine intermediate human approvals or cascading MCP freezes
When `autonomy.skip_intermediate_approvals = true` (default), the engine and worker intake SHALL NOT pause runs for routine intermediate approvals (`triage_confirm`, `audit_confirm`, `feature_plan`, `plan_review_rejected`, non-blocking `open_pr_overlap`), and missing MCP capabilities SHALL NOT cascade-block unrelated tasks behind one failing shared blocker.

#### Scenario: Routine triage and feature work proceed without approval pause
- **WHEN** a task arrives with moderate triage confidence or `work_type = "feature"` under `skip_intermediate_approvals = true`
- **THEN** the worker routes and executes the task directly without creating a `triage_confirm` or `feature_plan` approval wait state.

#### Scenario: Missing MCP capability does not cascade-block unrelated tasks
- **WHEN** a task reports a missing read-only MCP capability while another shared MCP blocker has failed
- **THEN** the system does not attach unrelated subsequent tasks onto the already-failed blocker ticket.
