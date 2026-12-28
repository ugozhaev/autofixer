## MODIFIED Requirements

### Requirement: Multi-workflow execution (bugfix, feature, chore, research, self-repair)
The engine SHALL support distinct workflow state machines selected by triage: `bugfix`, `feature`, `chore`, `research`, and `self-repair`. Autonomous `self-repair` runs SHALL operate only on an isolated copy against frozen safety, test, and deploy gates, never auto-merging or deploying unmerged code; opt-in runtime deployment SHALL occur only after explicit human merge.

#### Scenario: Feature workflow pauses for human plan approval
- **WHEN** a task is classified as `feature` and the agent finishes generating the plan
- **THEN** the run enters `awaiting_approval`, notifies the operator via Control API and configured messengers, and does not generate or apply code edits until explicitly approved

#### Scenario: Self-repair cannot auto-deploy or modify frozen safety checks
- **WHEN** a self-repair run proposes changes to `autofixer` itself, including any attempt to edit `autofixer/core/runtime_deploy.py` or other frozen safety files
- **THEN** edits to frozen safety or deploy files are rejected by `SelfRepairGuard`, valid patches are tested on an isolated copy against the frozen base test/security suite, published only as a local `repair/*` branch or PR, and never applied to the live runtime before explicit human merge
