## ADDED Requirements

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
