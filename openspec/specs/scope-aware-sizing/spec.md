# scope-aware-sizing Specification

## Purpose

TBD - created by archiving change ticket-audit-and-sizing. Update Purpose after archive.

## Requirements

### Requirement: Post-Exploration Scope and Complexity Sizing
After repository exploration selects candidate files, the platform SHALL refine the starting complexity tier (`low`, `medium`, `high`) based on actual explored repository count, file count, and risk heuristics before invoking the executor model.

#### Scenario: Multi-repo or broad change upgrades starting tier
- **WHEN** exploration spans multiple repositories or exceeds the single-tier file threshold
- **THEN** the effective starting complexity tier SHALL be upgraded (e.g., `low` to `medium` or `high`) to avoid wasted low-tier attempts

#### Scenario: Small single-file change starts on low tier
- **WHEN** exploration identifies a bounded change within a small file set in one repository with no risk paths
- **THEN** execution SHALL start on the `low` tier and escalate only on verification failure or reviewer rejection

### Requirement: Sensitive-Path and Task-Type Approval Guardrails
Projects SHALL support configurable `risk_paths` and `skip_task_types` (defaulting to skipping `Epic`) so high-risk or underspecified items pause for human approval or route to human review before any code edits.

#### Scenario: Sensitive file triggers approval gate
- **WHEN** explored or planned paths match a configured `risk_paths` glob (such as database migrations or auth/billing modules)
- **THEN** the workflow SHALL pause with `awaiting_approval` and create a pending approval record instead of publishing patches autonomously

#### Scenario: Epic task is skipped automatically
- **WHEN** a pending board task has `task_type` listed in `backlog.skip_task_types` (default `["Epic"]`)
- **THEN** the worker SHALL skip autonomous execution and record an audit/skip event

### Requirement: Repro-First Already-Fixed Detection for Bugs
For `bug` workflows with a reproduction command or test, the engine SHALL verify whether the generated reproducer actually fails on the base revision and MUST short-circuit cleanly if the bug does not reproduce on current `HEAD`.

#### Scenario: Bug reproducer passes on base revision
- **WHEN** candidate verification reports `repro_failed_before == False` while `repro_passed_after == True` (repro already passes on base `HEAD`)
- **THEN** the engine SHALL stop without publishing a patch and return status `not_reproducible` with a summary explaining the bug could not be reproduced on the current revision
