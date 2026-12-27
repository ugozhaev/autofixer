# backlog-priority-quotas Specification

## Purpose

TBD - created by archiving change ticket-audit-and-sizing. Update Purpose after archive.

## Requirements

### Requirement: Fresh-First Task Prioritization
When multiple pending tasks exist on a board, the worker SHALL prioritize fresh tasks (created within `backlog.stale_after_days`) ahead of aged backlog items, ordering fresh tasks oldest-first (FIFO) or by priority and aged backlog tasks separately.

#### Scenario: Fresh bug is processed ahead of aged backlog
- **WHEN** a board returns both a 60-day-old backlog task and a newly created task from today
- **THEN** the scheduler SHALL select the fresh task first regardless of board listing order

### Requirement: Per-Project Daily Backlog Count and Cost Quotas
External project profiles SHALL support an optional `[backlog]` policy specifying `stale_after_days`, `daily_backlog_limit`, and `daily_backlog_cost_usd` enforced via SQLite state so aged backlog processing cannot starve fresh tasks or exhaust project daily budgets.

#### Scenario: Aged backlog pauses once daily backlog quota is reached
- **WHEN** a project has already processed `daily_backlog_limit` aged tasks today (or spent `daily_backlog_cost_usd` on aged tasks)
- **THEN** subsequent aged backlog tasks SHALL be deferred until the next UTC day while fresh tasks remain eligible for immediate execution
