# incident-diagnostics Specification

## Purpose

TBD - created by archiving change staged-agentic-execution-and-diagnostics. Update Purpose after archive.

## Requirements

### Requirement: Self-repair daily quota counts only ticketed incidents
The supervisor's daily self-repair quota (`max_self_repair_per_day`) SHALL count only fingerprints with `status = 'ticketed'` created within the lookback window, ignoring `resolved` or `suppressed` records.

#### Scenario: Resolved fingerprints do not block new self-repair tickets
- **WHEN** `monitor_fingerprints` contains resolved records for the self-repair project alongside fewer than `max_self_repair_per_day` `ticketed` records within 24 hours
- **THEN** `SupervisorEngine.sweep(apply=True)` still creates new self-repair tickets for newly recurring engine failures up to the `ticketed` daily limit.

### Requirement: Out-of-band read-only incident diagnostics
The supervisor SHALL support an independent read-only incident investigator that runs outside `WorkflowEngine` to diagnose recurring engine rejections, stale runs, and non-zero worker failures.

#### Scenario: Recurring failure or stale run triggers out-of-band diagnosis
- **WHEN** `SupervisorEngine.sweep(apply=True)` detects recurring engine failures (`>= failure_threshold`) or recovered `stale_runs` and an investigator is configured
- **THEN** the investigator gathers a compact, redacted diagnostic bundle (recent `state.db` events, run metadata, and an optional redacted worker log tail) and makes a single short read-only LLM call without invoking `WorkflowEngine`, `DockerCandidateRunner`, or `IndependentReviewer`
- **AND** produces a structured diagnosis (`summary`, `suspected_file`, `root_cause`, `recommended_action`, `is_engine_bug`) in the configured operator language.

#### Scenario: Diagnosed engine bug creates an enriched self-repair ticket and operator alert
- **WHEN** the investigator classifies an incident as an engine bug (`is_engine_bug = true`)
- **THEN** the supervisor includes the diagnosis (`root_cause`, `suspected_file`, `recommended_action`) in the self-repair ticket description and sends a deduplicated plain-language operator notification
- **WHEN** the investigator classifies an incident as operational/configuration (`is_engine_bug = false`, such as provider quota or profile policy)
- **THEN** the supervisor sends a deduplicated operator alert with the diagnosis without creating a code-change ticket in `autofixer-self`.

#### Scenario: Investigator failure never blocks supervisor recovery
- **WHEN** the LLM provider for the investigator is unavailable or returns an invalid reply
- **THEN** the supervisor records the error in its sweep report and continues deterministic recovery (stale-run cleanup, dependency unblocking, fallback signature-based ticketing, and notifications).

### Requirement: Self-repair safety invariants remain intact
Diagnostics and self-repair enhancements SHALL never weaken isolation, permit edits to frozen security or runtime-deploy files, or deploy unmerged self-repair code without human PR merge.

#### Scenario: Diagnostic bundle redacts secrets and PII
- **WHEN** worker logs or event details contain tokens, API keys, emails, or phone numbers
- **THEN** all text passed to the incident investigator, tickets, and operator notifications is redacted through `redact_text` before leaving the host.

### Requirement: Supervisor deploys runtime on externally merged self-repair PRs before unblocking dependents
When `SupervisorEngine.sweep(apply=True)` detects that a `self_repair` PR has been merged externally into the target branch and a runtime deploy hook is enabled, the supervisor SHALL invoke runtime deployment before unblocking tasks blocked by `self_repair_needed`.

#### Scenario: External GitHub merge of self-repair PR triggers deploy then unblocks dependents
- **WHEN** an operator merges a `self_repair` PR directly on the Git host and `SupervisorEngine.sweep(apply=True)` detects `already_merged = true`
- **THEN** the supervisor transitions the self-repair run to `merged`, invokes runtime deployment to update the clean runtime checkout and restart services, and only after deployment succeeds unblocks tasks waiting on `self_repair:<project_id>:<task_key>`.

#### Scenario: Failed deploy during supervisor sweep keeps dependents blocked and alerts operator
- **WHEN** `SupervisorEngine.sweep(apply=True)` detects an externally merged `self_repair` PR and runtime deployment fails or rolls back
- **THEN** the supervisor records the error in `report["errors"]`, sends a deduplicated operator alert with the redacted failure reason, and leaves `self_repair_needed` dependencies in `waiting` state until deployment succeeds.
