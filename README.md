# Autofixer

Universal, open-source autonomous multi-repo development and repair platform with two-container security isolation (`autofixer-author` / `autofixer-candidate`), tracker-agnostic polling, per-project LLM routing with independent review, built-in VPN/proxy transport, log-error intake, and a unified Control API + Web UI.

## Architecture

- `autofixer/core/` — multi-repo project profiles (`1 project = N repos`), security/PII sanitization, atomic multi-repo receipts, leases, and token/cost budgets with kill-switch.
- `autofixer/vcs/` — coordinated read-only multi-repo workspaces, cross-repo patch validation, two-phase `commit-tree`/`update-ref` publication, and optional draft PR/MR hosting providers (`github`, `forgejo`, `bitbucket`).
- `autofixer/trackers/` — pluggable board adapters (`vibe`, `github`, `forgejo`) and concurrent multi-board poller.
- `autofixer/monitors/` — read-only log/error intake with normalized fingerprinting, deduplication, storm protection, and PII redaction.
- `autofixer/triage/` — project routing on shared boards, work-type & complexity classification, and idea-to-ticket formalization.
- `autofixer/llm/` — isolated `author` container invocation, `proxy`/`vpn_sidecar` routing with fail-closed `preflight`, per-project tier escalation, and independent stronger reviewer.
- `autofixer/runners/` — offline `candidate` Docker runner (`network_mode: none`), external oracle plugin loader, and remote runner transport.
- `autofixer/workflows/` — bounded large-repo exploration and state machines for `bugfix`, `feature` (HITL plan approval), `chore`, `research`, and `self-repair`.
- `autofixer/control/` — unified Command/Query Service API, HTTP `/api/v1/*` + OpenAPI 3.1 + SSE, embedded Web UI, and MCP server adapter.
- `autofixer/messengers/` — allowlisted messenger gateway (starting with Telegram).
- `autofixer/observability/` — sanitized JSON stdout logs, zero-dependency SQLite WAL journal/state, and optional fail-safe sinks (`clickhouse`, `otlp` for Langfuse/Phoenix/Grafana, `sentry`).
- `docker/` — autonomous Docker Compose definitions (`author`, `candidate`, `vpn`, `keeper`, `test`).
- `clients/herdr-mod/` — optional standalone Herdr Desktop (`gpui-kit`) status/approval panel consuming `/api/v1/*`.
- `examples/` — sanitized profile, model routing, and runtime configuration templates (real profiles and secrets live strictly outside this repository).

## CLI Usage

```sh
# Validate an external multi-repo profile
python3 -m autofixer.cli validate-profile --profile /path/to/profile.toml

# Export profile JSON Schema
python3 -m autofixer.cli validate-profile --schema

# Inspect local state and budgets
python3 -m autofixer.cli status --profiles-dir /path/to/profiles

# Start HTTP/OpenAPI/SSE Control API + embedded Web UI
AUTOFIXER_CONTROL_TOKEN=... python3 -m autofixer.cli control --profiles-dir /path/to/profiles --port 8420

# Run stdio MCP server over the same Service API
python3 -m autofixer.cli mcp --profiles-dir /path/to/profiles --scope read
```

## Verification

```sh
bash check.sh all
```
