# staged-agentic-execution Specification

## Purpose

TBD - created by archiving change staged-agentic-execution-and-diagnostics. Update Purpose after archive.

## Requirements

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

### Requirement: Open-PR and sibling-task awareness in Phase 1 investigation and plan review
When Phase 1 read-only investigation or independent `plan_review` runs for a task, the platform SHALL supply redacted summaries of currently open Pull/Merge Requests across the project's repositories and active/recent sibling tasks in the same project, treated as untrusted data.

#### Scenario: Investigation detects an unmerged open PR that already solves the ticket
- **WHEN** Phase 1 investigation identifies that an open unmerged PR already resolves the ticket's root cause (even when the PR branch name does not contain the ticket key) and sets `covered_by_open_pr`
- **THEN** the engine stops before editing, records a `covered_by_open_pr` dependency linking the ticket to that external PR, pauses the run in `awaiting_approval` with `kind = "covered_by_open_pr"`, and posts a human-readable summary with the clickable PR link.

#### Scenario: Investigation identifies sibling duplicate tasks sharing the same root cause
- **WHEN** Phase 1 investigation identifies active sibling tasks in the same project that describe the exact same underlying defect (`duplicate_of_tasks`)
- **THEN** if one of those sibling tasks already has an active `running` or `published` fix, the current task links to it as `duplicate_of` and pauses cleanly in `awaiting_approval` instead of duplicating work
- **AND** if no fix exists yet, the current task proceeds as the primary fix and records `duplicate_of` links so its PR covers and cross-references all linked sibling tickets.

#### Scenario: Independent plan review catches overlap with an open PR or sibling task
- **WHEN** `plan_review` receives open PRs and sibling task context alongside the proposed plan and detects that the plan duplicates an open PR or conflicts with in-flight sibling work
- **THEN** the reviewer can reject or request revision citing the overlapping PR or sibling ticket before Phase 2 modifies any files.

### Requirement: Deterministic file-overlap gate against open external PRs
Before entering Phase 2 editing (using planned target files) and before publishing a candidate patch (using modified files), the engine SHALL check whether any touched file in a repository overlaps with changed files of an open external PR on that repository.

#### Scenario: Exact file overlap with an open external PR pauses for operator confirmation
- **WHEN** planned target files or candidate patch files intersect with `list_pr_files` of an open non-autofixer PR in the same repository (and the operator has not explicitly approved proceeding)
- **THEN** the engine stops before creating a duplicate PR, pauses the run in `awaiting_approval` with `kind = "open_pr_overlap"` listing the PR URL, author, branch, and overlapping file paths, and allows operator approval to override and continue.

### Requirement: Safe read-only inspection of generated MCP tool schemas in agentic mode
In sandboxed agentic mode, read-only shell command validation SHALL permit reading generated MCP schema files under `/tmp/.gemini/antigravity-cli/mcp/` while continuing to block credential mounts (`/run`), system paths (`/etc/`, `/proc/`, `/sys/`), and other `/tmp/.gemini` locations.

#### Scenario: Listing MCP schema directory does not reject Phase 1 investigation
- **WHEN** an agentic session executes a read-only command such as `ls -la /tmp/.gemini/antigravity-cli/mcp/<server>/` or reads a schema JSON file inside that directory
- **THEN** command validation allows it without raising a disallowed-command rejection
- **AND** commands accessing `/run/agy-auth`, `/run/mcp-config.json`, or `/tmp/.gemini/other` remain rejected.

### Requirement: Watched-chat resolution context in Phase 1 investigation and plan review
When Phase 1 read-only investigation or independent `plan_review` runs for a ticket, the platform SHALL supply redacted thread replies for that ticket's originating chat message (if any) plus recent resolution-hint messages from the project's watched chats, treated as untrusted data.

#### Scenario: Investigation detects resolution announced in chat and pauses for confirmation
- **WHEN** Phase 1 investigation determines from a thread reply or a recent project-chat resolution announcement that the ticket (or a group of equivalent tickets) has already been fixed or deployed and sets `resolved_in_chat`
- **THEN** the workflow engine stops before editing code, pauses the run in `awaiting_approval` with `kind = "resolved_in_chat"` citing the redacted chat snippet and author, emits a `dedup:paused` journal event, and never auto-closes the ticket to `DONE`.

#### Scenario: Operator approval overrides chat-resolution pause
- **WHEN** an operator approves a `resolved_in_chat` approval record and the ticket is re-run
- **THEN** the workflow engine honors the override and proceeds with normal planning and implementation.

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
