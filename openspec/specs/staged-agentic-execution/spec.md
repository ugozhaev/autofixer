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
