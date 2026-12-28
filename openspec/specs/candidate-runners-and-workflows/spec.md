# candidate-runners-and-workflows Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Strictly offline candidate verification container
All untrusted candidate code and tests SHALL execute inside an isolated `candidate` environment with `network_mode: none`, read-only root filesystem, dropped capabilities, strict CPU/memory/PID/time limits, and zero credentials or tracker tokens.

#### Scenario: Candidate code attempts outbound network access
- **WHEN** a candidate patch or author-generated test attempts to open an outbound TCP/HTTP connection during verification
- **THEN** the network call fails immediately due to `network_mode: none` and no external endpoint is reached

### Requirement: Pluggable verification runners (Docker, oracle plugin, remote runner)
The system SHALL support three verification runner modes configured per project profile: standard offline Docker runner (running profile verification commands per affected repository and optional cross-repo checks), external oracle plugin (loaded from outside `autofixer` without domain logic in core), and remote runner (delegating verification to a configured remote host under the same structured verdict contract).

#### Scenario: Standard Docker runner validates reproduction before and after patch
- **WHEN** a bugfix candidate adds or provides a reproduction test and a code fix
- **THEN** the runner executes the reproduction test against the unmodified base tree (confirming it fails), applies the candidate patch, re-runs the reproduction test (confirming it passes), and runs the regression suite (confirming zero regressions)

#### Scenario: External oracle plugin evaluates a specialized project
- **WHEN** a project profile configures an external oracle plugin path outside `autofixer`
- **THEN** the engine delegates candidate evaluation to that plugin and uses its structured pass/fail verdict without importing any domain-specific modules in core

### Requirement: Safe read-only exploration for large repositories
For repositories larger than a single prompt budget, the system SHALL support a bounded read-only exploration stage that provides the model with a sanitized repository tree map and allows requesting specific profile-approved files (including project instruction files such as `AGENTS.md` when allowed) within strict file count and byte limits, without exposing forbidden paths or executing shell commands.

#### Scenario: Large repository selects relevant files before planning
- **WHEN** a task targets a multi-hundred-file repository
- **THEN** the exploration stage selects only a bounded subset of profile-approved files (for example up to the configured max files and total bytes) and rejects any request touching forbidden paths (`secrets`, `.env`, tests if disallowed, etc.)

### Requirement: Multi-workflow execution (bugfix, feature, chore, research, self-repair)
The engine SHALL support distinct workflow state machines selected by triage: `bugfix`, `feature`, `chore`, `research`, and `self-repair`. Autonomous `self-repair` runs SHALL operate only on an isolated copy against frozen safety, test, and deploy gates, never auto-merging or deploying unmerged code; opt-in runtime deployment SHALL occur only after explicit human merge.

#### Scenario: Feature workflow pauses for human plan approval
- **WHEN** a task is classified as `feature` and the agent finishes generating the plan
- **THEN** the run enters `awaiting_approval`, notifies the operator via Control API and configured messengers, and does not generate or apply code edits until explicitly approved

#### Scenario: Self-repair cannot auto-deploy or modify frozen safety checks
- **WHEN** a self-repair run proposes changes to `autofixer` itself, including any attempt to edit `autofixer/core/runtime_deploy.py` or other frozen safety files
- **THEN** edits to frozen safety or deploy files are rejected by `SelfRepairGuard`, valid patches are tested on an isolated copy against the frozen base test/security suite, published only as a local `repair/*` branch or PR, and never applied to the live runtime before explicit human merge
