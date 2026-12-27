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
The system SHALL apply secret and PII detection/redaction at every untrusted ingress and external egress boundary: tracker cards, log monitor payloads, messenger messages, model prompts, candidate outputs, tracker comments, Control API responses, and external telemetry sinks.

#### Scenario: Ticket containing customer phone number is blocked from model prompt
- **WHEN** a task description contains a raw customer phone number or credential token
- **THEN** the system rejects or redacts it according to boundary policy and never transmits raw secrets or PII to an LLM provider or external telemetry sink

### Requirement: Fail-safe optional external telemetry sinks
The system SHALL support optional external sinks independent of core SQLite storage: configurable `ClickHouse` (durable at-least-once spool), `OTLP` (GenAI spans for self-hosted Langfuse v3 / Phoenix / Grafana, metadata-only by default), and scrubbed `Sentry` crash reporting. Failure of any external sink SHALL NOT halt core execution or corrupt local receipts.

#### Scenario: Unreachable ClickHouse or OTLP endpoint does not block repair
- **WHEN** an optional OTLP or ClickHouse sink returns network errors during a run
- **THEN** the failure is logged and buffered/dropped per sink policy while the repair workflow, SQLite journal, and publication complete normally
