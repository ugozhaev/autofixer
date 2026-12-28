## MODIFIED Requirements

### Requirement: Self-repair safety invariants remain intact
Diagnostics and self-repair enhancements SHALL never weaken isolation, permit edits to frozen security or runtime-deploy files, or deploy unmerged self-repair code without human PR merge.

#### Scenario: Diagnostic bundle redacts secrets and PII
- **WHEN** worker logs or event details contain tokens, API keys, emails, or phone numbers
- **THEN** all text passed to the incident investigator, tickets, and operator notifications is redacted through `redact_text` before leaving the host.

## ADDED Requirements

### Requirement: Supervisor deploys runtime on externally merged self-repair PRs before unblocking dependents
When `SupervisorEngine.sweep(apply=True)` detects that a `self_repair` PR has been merged externally into the target branch and a runtime deploy hook is enabled, the supervisor SHALL invoke runtime deployment before unblocking tasks blocked by `self_repair_needed`.

#### Scenario: External GitHub merge of self-repair PR triggers deploy then unblocks dependents
- **WHEN** an operator merges a `self_repair` PR directly on the Git host and `SupervisorEngine.sweep(apply=True)` detects `already_merged = true`
- **THEN** the supervisor transitions the self-repair run to `merged`, invokes runtime deployment to update the clean runtime checkout and restart services, and only after deployment succeeds unblocks tasks waiting on `self_repair:<project_id>:<task_key>`.

#### Scenario: Failed deploy during supervisor sweep keeps dependents blocked and alerts operator
- **WHEN** `SupervisorEngine.sweep(apply=True)` detects an externally merged `self_repair` PR and runtime deployment fails or rolls back
- **THEN** the supervisor records the error in `report["errors"]`, sends a deduplicated operator alert with the redacted failure reason, and leaves `self_repair_needed` dependencies in `waiting` state until deployment succeeds.
