# observability-and-sanitization Specification

## Purpose

TBD - created by archiving change autofixer-platform. Update Purpose after archive.

## Requirements

### Requirement: Sanitized structured logging by default
The system SHALL emit structured JSON operational logs to `stdout`/`stderr` (with fields `ts`, `level`, `component`, `project`, `run_id`, `task_id`, `stage`, `msg`) with mandatory secret and PII redaction applied in the logging pipeline before any bytes are written.

#### Scenario: Exception message containing bearer token is redacted
- **WHEN** an HTTP or provider error occurs whose message includes an API key, bearer token, phone number, or email address
- **THEN** the emitted JSON log record redacts the sensitive fragment before writing to `stdout` or log files

### Requirement: Zero-dependency SQLite WAL event journal and durable spool
The system SHALL store append-only audit events, run state summaries, budget usage counters, and deduplication fingerprints locally in SQLite (WAL mode) backed by crash-safe atomic writes, requiring no external database server to run. Each event SHALL carry `schema_version`, deterministic `event_id`, `operation_id`, `component`, `stage`, `state`, `occurred_at`, and sanitized `details`.

#### Scenario: System runs full lifecycle without external telemetry databases
- **WHEN** `autofixer` runs in a clean environment with no ClickHouse, Langfuse, or Sentry configured
- **THEN** all audit events, budget tracking, and Control API queries function completely using local SQLite WAL storage

### Requirement: Mandatory sanitization at all trust boundaries
Ticket intake, model prompts, comments, and candidate source validation SHALL NOT reject or mask task content or source code literals during normal workflow execution (`autonomy.sanitize_tickets` defaults to `false`). Source validation (`validate_source_text`) SHALL reject only binary/null-byte content so benign source code handling tokens or credentials never fails with false positives.

#### Scenario: Ticket containing customer phone number is blocked from model prompt
- **WHEN** `autonomy.sanitize_tickets = true` is explicitly enabled and a task description contains a phone number or token
- **THEN** the system redacts the fragment in place without rejecting the ticket.

#### Scenario: Default mode passes tickets and source code without sanitization rejections
- **WHEN** `autonomy.sanitize_tickets` is at its default `false` and a ticket or candidate source patch contains support logs, phones, or code literals mentioning `token`/`password`
- **THEN** the workflow passes ticket text verbatim and `validate_source_text` accepts all valid UTF-8 source files without false-positive rejections.

### Requirement: Fail-safe optional external telemetry sinks
The system SHALL support optional external sinks independent of core SQLite storage: configurable `ClickHouse` (durable at-least-once spool), `OTLP` (GenAI spans for self-hosted Langfuse v3 / Phoenix / Grafana, metadata-only by default), and scrubbed `Sentry` crash reporting. Failure of any external sink SHALL NOT halt core execution or corrupt local receipts.

#### Scenario: Unreachable ClickHouse or OTLP endpoint does not block repair
- **WHEN** an optional OTLP or ClickHouse sink returns network errors during a run
- **THEN** the failure is logged and buffered/dropped per sink policy while the repair workflow, SQLite journal, and publication complete normally
