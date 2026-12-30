# Spec Delta

## MODIFIED Requirements

### Requirement: Two-phase local branch publication and crash recovery
The system SHALL publish validated changes locally via Git plumbing (`commit-tree`, `update-ref`) without `checkout`, `reset`, or default `push`. Multi-repo publication SHALL write prepared SHAs to a durable `"publishing"` receipt, re-verify lease ownership, update `refs/heads/repair/<key>-v<version>` in every affected repo, and mark the receipt `"published"`. Worker startup and supervisor sweeps SHALL automatically recover any `"publishing"` receipt whose lease is free before claiming new work.

#### Scenario: Partial publication failure recovers cleanly on resume
- **WHEN** the process crashes after updating `repair/proj-42-v3` in repository `api` but before updating `repair/proj-42-v3` in repository `web`
- **THEN** on restart, recovery reads the durable receipt, verifies the already-published commit in `api` and the prepared commit in `web` against their recorded hashes and ownership, finishes updating `web`, and marks the receipt `status = "published"` (or quarantines the task with the exact per-repo state if ownership or base changed)

#### Scenario: Completed publication finalizes receipt status
- **WHEN** two-phase local branch publication updates all affected repositories without error
- **THEN** the project receipt is updated to `status = "published"` so subsequent startup scans do not treat it as an interrupted publication
