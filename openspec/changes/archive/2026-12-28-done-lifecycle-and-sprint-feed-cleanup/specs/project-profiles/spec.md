# project-profiles Delta Specification

## ADDED Requirements

### Requirement: Explicit terminal done column configuration
Project tracker profiles SHALL support an optional `tracker.done` field specifying the terminal column or closed state name used when closing completed, already-done, or obsolete tasks. When omitted, column-based trackers SHALL default to `"DONE"` and issue-state trackers (GitHub Issues, Forgejo Issues) SHALL default to `"closed"`. The configured `done` value SHALL be non-empty when set and distinct from `todo`, `progress`, `review`, `rework`, and `approval`.

#### Scenario: Profile defines explicit done column
- **WHEN** an operator profile configures `tracker.done = "Готово"` alongside distinct `todo`, `progress`, `review`, and `rework` columns
- **THEN** profile validation succeeds and exposes `done = "Готово"` on the loaded tracker configuration

#### Scenario: Profile omits done column and receives safe default
- **WHEN** an operator profile omits `tracker.done`
- **THEN** validation succeeds with `done = "DONE"` for Vibe/memory trackers and `done = "closed"` for GitHub/Forgejo trackers

#### Scenario: Conflicting done column is rejected fail-closed
- **WHEN** a profile sets `tracker.done` to the same value as `tracker.rework` or `tracker.progress`
- **THEN** profile validation fails closed with a clear error before polling or mutating any board
