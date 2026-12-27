# Design

## Context

See `proposal.md` for motivation and capability scope.
Currently `/home/user/dev/autofixer` contains a working single-project prototype copied from a legacy codebase:
- Reusable low-level building blocks exist (`receipts.py` atomic POSIX lock + `fsync` writes, `sensitive.py` PII/secret regex detector, `infra/` ClickHouse Keeper lease container + `worker/lease.py`, `worker/author.py` / `worker/executor.py` / `worker/harness.py` isolated provider invocation, `worker/repository.py` git plumbing without checkout/push, `worker/workspace.py` non-checkout worktree export, `journal.py` durable `pending/` -> `ack/` spool).
- However, the codebase is tightly coupled to a single repo inside `cwd`, hardcoded path allowlists, a single Vibe endpoint, a single ClickHouse database, and domain-specific checker logic/fixtures, plus internal company URLs/paths that cannot be pushed to the public GitHub repository (`github.com/ugozhaev/autofixer`).

All tests, linting, and type checking must run cleanly inside Docker (`bash check.sh`), with zero host Python package assumptions and zero internal credentials or project profiles committed to the repo.

## Goals / Non-Goals

**Goals:**
- Establish a clean, modular Python 3.13 package layout (`autofixer/`) with explicit layer boundaries and zero project-specific domain logic.
- Make `1 project = N repositories` the native model everywhere (profiles, workspaces, patches, verification, review, publication, receipts).
- Provide zero-dependency local defaults (stdlib + SQLite WAL + Docker Compose) while keeping optional adapters pluggable (HTTP/OpenAPI Control API, Web UI, Herdr mod, Telegram messenger, MCP server, ClickHouse/OTLP/Sentry sinks, Bitbucket/GitHub/Forgejo PR providers, VPN sidecar).
- Ensure every stage in the roadmap (Echelon 1 -> Echelon 2 -> Echelon 3) leaves `bash check.sh` green in Docker and ready for public release.

**Non-Goals:**
- Introducing a separate schema DSL toolchain (e.g., TypeSpec, Protobuf) — Python typed models generate JSON Schema and OpenAPI 3.1 directly.
- Auto-merging PRs, auto-deploying production services, or allowing `self-repair` to restart/mutate the live `autofixer` process.
- Hosting private company profiles, secrets, or proprietary oracle plugins inside this repository.

## Decisions

### 1. Package Layout and Layer Boundaries

```text
autofixer/
├── __init__.py
├── cli.py                        # Entry points: run, control, mcp, validate-profile, status
├── core/
│   ├── models.py                 # Typed immutable models (ProjectProfile, RepoConfig, Task, Run, Verdict, PatchSet)
│   ├── profiles.py               # Versioned TOML loader, strict path/schema validator, JSON Schema export
│   ├── receipts.py               # Atomic fsync persistence, POSIX locks, multi-repo receipt & quarantine
│   ├── budgets.py                # Per-task, daily per-project, global token/cost & concurrency guardrails
│   ├── lease.py                  # Lease protocol + local SQLite/file lease & Keeper lease backend
│   └── security.py               # Secret/PII detector and redactor used across all boundaries
├── vcs/
│   ├── workspace.py              # MultiRepoWorkspace (detached --no-checkout worktrees, <alias>/<path>)
│   ├── patch.py                  # Cross-repo path validation, unique-context replacement, unified diff builder
│   ├── publish.py                # Two-phase commit-tree + update-ref publication & crash recovery
│   └── hosting/                  # Optional draft PR/MR + rework comment readers
│       ├── base.py               # HostingProvider protocol (local-only default)
│       ├── github.py
│       ├── forgejo.py
│       └── bitbucket.py
├── trackers/
│   ├── base.py                   # TrackerAdapter protocol, capability flags, neutral Task model
│   ├── poller.py                 # Concurrent multi-board poller with isolated error handling & backoff
│   ├── vibe.py                   # Configurable Vibe MCP/HTTP adapter (endpoint & auth from env/profile)
│   ├── github_issues.py
│   └── forgejo_issues.py
├── monitors/
│   ├── base.py                   # LogMonitor protocol, normalized ErrorEvent, fingerprint generator
│   ├── dedup.py                  # SQLite-backed active/cooldown dedup & error-storm circuit breaker
│   ├── sources/                  # file_tail, docker_logs, clickhouse_logs, sentry_issues
│   └── intake.py                 # Sanitize -> dedup -> auto ticket or confirm proposal
├── triage/
│   ├── classifier.py             # Structured LLM/rule classifier: project (shared board), type, complexity
│   └── formalizer.py             # Turn raw messenger text / monitor event into structured draft ticket
├── llm/
│   ├── author_entry.py           # Entry point executed inside the isolated `author` container
│   ├── providers.py              # Codex, Claude, DeepSeek, OpenAI-compatible HTTP, Antigravity (host sandbox)
│   ├── executor.py               # Docker invocation of `author` container + VPN/proxy transport wiring
│   ├── router.py                 # Per-project model matrix, complexity tiering, escalation, separate reviewer
│   └── store.py                  # Crash-safe ProposalStore (prompt/intent/received/rejected receipts)
├── runners/
│   ├── base.py                   # VerificationRunner protocol, VerificationResult
│   ├── docker_runner.py          # Offline `candidate` container (network_mode=none), per-repo + cross-repo checks
│   ├── plugin_runner.py          # External operator-supplied oracle plugin loader (outside repo)
│   └── remote_runner.py          # Remote runner transport (SSH/HTTP worker) with strict verdict validation
├── workflows/
│   ├── explorer.py               # Bounded read-only repo map & file fetcher for large repos
│   ├── stages.py                 # Staged JSON-schema controller (analysis, plan, repro_test, edit, decision)
│   ├── reviewer.py               # Independent stronger-model review over unified multi-repo diff
│   ├── engine.py                 # Workflow dispatch: bugfix, feature (HITL approval), chore, research, self_repair
│   └── self_repair.py            # Isolated-copy guard + frozen base test gate enforcement
├── observability/
│   ├── logging.py                # Sanitized structured JSON logging handler to stdout/stderr
│   ├── store.py                  # SQLite (WAL) schema: events, runs, budgets, fingerprints, approvals, idempotency
│   ├── journal.py                # Append-only EventJournal + durable spool + pluggable EventSink fan-out
│   └── sinks/                    # clickhouse.py, otlp.py (Langfuse/Phoenix/Grafana), sentry.py
├── control/
│   ├── service.py                # Unified Command/Query Service API (all mutations, idempotency, scopes)
│   ├── http.py                   # Thin HTTP /api/v1/* + auto OpenAPI 3.1 + SSE stream + static Web UI
│   ├── mcp.py                    # Thin MCP stdio/HTTP server mapping Service API operations 1:1
│   └── web/                      # Lightweight embedded Web UI (single-origin HTML/JS/CSS over /api/v1 & SSE)
└── messengers/
    ├── base.py                   # MessengerAdapter protocol, strict sender allowlist, command/idea router
    └── telegram.py               # Telegram Bot API adapter (polling/webhook, inline approve/reject buttons)

docker/
├── author.compose.yaml           # autofixer-author (network/proxy/vpn-sidecar, RO root, no repo)
├── candidate.compose.yaml        # autofixer-candidate (network_mode=none, RO root, strict ulimits)
├── vpn.compose.yaml              # Optional autofixer-vpn sidecar (externally mounted VPN config + kill-switch)
├── keeper.compose.yaml           # Optional ClickHouse Keeper distributed lease stack
├── test.compose.yaml             # autofixer-checks (offline unittest + ruff + mypy/pyright)
└── keeper/                       # keeper.xml, lease.Dockerfile, lease.py
clients/
└── herdr-mod/                    # Optional standalone `herdr-app` gpui-kit mod client consuming /api/v1
examples/
├── profile.single-repo.toml      # Sanitized example profile (single repo)
├── profile.multi-repo.toml       # Sanitized example profile (multi-repo + PR delivery + log monitor)
├── models.toml                   # Example per-project model tiers, escalation, reviewer, VPN/proxy
└── execution.toml                # Example global runtime, budgets, Control API & telemetry sinks
```

**Rationale vs alternatives:**
- Putting everything under `autofixer/` eliminates fragile root-level imports and makes packaging (`pyproject.toml`, `python3 -m autofixer`) clean for an open-source GitHub repo.
- Keeping `examples/` sanitized and externalizing real profiles enforces the security boundary and prevents accidental secret leakage.

### 2. Multi-Repo Profile Schema & External Storage

- Profiles are versioned TOML files (`schema_version = 1`) loaded from `--profile <file>` or `--profiles-dir <dir>`.
- Each profile defines:
  - `[project]`: `id`, `mode` (`standard` | `self_repair`), `autonomy` (`auto_bugfix`, `approve_features`, `approve_ambiguous_triage`, `approve_monitors`), `max_concurrency`.
  - `[tracker]`: `board_id`, `type` (`vibe` | `github` | `forgejo`), `match` rules (project/team/labels/columns), `poll_interval_s`.
  - `[repos.<alias>]` (1 or more): `path` (or `url` + local clone dir), `base`, `read_paths`, `edit_paths`, `forbidden_paths`, `max_file_bytes`, `max_changed_files`, `verify_commands`, `candidate_image`, optional `[repos.<alias>.delivery]` (`mode = "local_only" | "draft_pr"`, `provider`, `merge_order`).
  - `[cross_repo]` (optional): `integration_command`, `candidate_image`, `merge_order = ["api", "web"]`.
  - `[runner]`: `kind` (`docker` | `plugin` | `remote`), `plugin_path` (external), `remote_host` / `remote_url`.
  - `[models]`: per-complexity executor tiers (`low`, `medium`, `high`), `escalation = true/false`, `reviewer`, `triage`, `max_attempts`.
  - `[budgets]`: `max_tokens_per_task`, `max_cost_usd_per_task`, `daily_cost_usd`, `daily_tokens`.
  - `[monitors.<name>]` (optional): `source`, `query`, `interval_s`, `dedup_cooldown_s`, `storm_limit_per_hour`, `intake_mode` (`auto` | `confirm`).
- JSON Schema is generated directly from the Python profile dataclasses/validators (`autofixer validate-profile`).

### 3. Two-Phase Multi-Repo Publication & Crash Recovery

- **Receipt schema (`schema_version = 2`)** stores: `run_id`, `board_id`, `task_key`, `task_version`, `fingerprint`, `status` (`claiming`, `claimed`, `awaiting_approval`, `publishing`, `pending_delivery`, `done`, `quarantined`, `changed`, `superseded`, `paused`), `lease`, `bases: {alias: sha}`, `prepared_commits: {alias: commit_sha}`, `published_refs: {alias: bool}`, `pr_urls: {alias: url}`, `branch`.
- **Two-phase commit across N repos:**
  1. Verify every repo is clean on `bases[alias]` and workspace integrity matches snapshot.
  2. In each modified repo, build tree + audit record blob (`records/<key>-v<version>.json` or controller-only record per profile) and create commit object via `commit-tree` (no ref update yet).
  3. Persist `status = "publishing"` with `prepared_commits` and per-file SHA-256 digests to the durable receipt (`fsync`).
  4. Re-check lease ownership and tracker task version/fingerprint.
  5. Update `refs/heads/repair/<key>-v<version>` using `git update-ref <ref> <commit> 0000...` in each modified repo, recording each confirmed ref.
  6. On crash mid-step 5, `resume()` inspects each repo: already-updated refs must match `prepared_commits[alias]`; remaining refs are verified against digests and ownership and finished cleanly, or quarantined with an exact per-repo status report.

### 4. First-Class VPN / Proxy Transport for `author`

- Configured globally or per provider in `models.toml` / `execution.toml`:
  - `network.mode = "direct" | "proxy" | "vpn_sidecar"`
  - `network.require_vpn = true | false`
  - `network.proxy_url = "http://host.docker.internal:7890"` (or `socks5h://...`), `network.no_proxy = "localhost,127.0.0.1"`
  - `network.vpn_service = "autofixer-vpn"`, `network.healthcheck_url`
- In `proxy` mode: `executor.py` passes only whitelisted proxy env vars into `autofixer-author` (and host `agy` sandbox), adding `--add-host=host.docker.internal:host-gateway` when targeting a host proxy.
- In `vpn_sidecar` mode: `docker/vpn.compose.yaml` runs `autofixer-vpn` with an externally mounted VPN config (`AUTOFIXER_VPN_CONFIG`, never inside the repo); `autofixer-author` attaches via `network_mode: service:autofixer-vpn` (or an `internal: true` bridge whose sole egress is the VPN proxy), guaranteeing fail-closed kill-switch behavior if the tunnel drops.
- `preflight()` verifies VPN/proxy health and provider reachability before claiming tasks; `autofixer-candidate` unconditionally keeps `network_mode: none`.

### 5. Local Storage, Event Journal & Optional Telemetry Sinks

- **Default store**: SQLite 3 in WAL mode (`~/.local/state/autofixer/state.db` or `AUTOFIXER_STATE_DIR/state.db`) with tables:
  - `events` (append-only: `event_id` PK, `schema_version`, `operation_id`, `project_id`, `run_id`, `component`, `stage`, `state`, `attempt`, `occurred_at`, `details_json`)
  - `runs` (materialized current state for fast Control API/Web UI queries: status, branch, repos, cost/tokens, reviewer verdict, approval state)
  - `budget_usage` (daily/project/task token and USD counters)
  - `monitor_fingerprints` (fingerprint PK, project_id, first_seen, last_seen, count, ticket_key, cooldown_until, status)
  - `approvals` (approval_id, run_id, kind, payload_json, status, decided_by, decided_at)
  - `idempotency_keys` (key PK, command, response_json, created_at)
  - `ideas` (inbox items submitted via messengers/MCP prior to formalization)
- **EventSink fan-out**: `EventJournal.emit()` commits to SQLite first (primary source of truth), publishes to the in-process SSE bus, and dispatches asynchronously/safely to configured optional sinks:
  - `ClickHouseSink`: durable `pending/` -> `ack/` spool with configurable URL/database/table/credentials.
  - `OtlpSink`: OpenTelemetry HTTP/JSON (`v1/traces`) with GenAI semantic conventions (`gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.*`), compatible with self-hosted Langfuse v3, Arize Phoenix, and Grafana. Metadata-only by default; sanitized prompt/response opt-in flag.
  - `SentryHook`: optional `SENTRY_DSN` with mandatory `before_send` scrubbing via `core.security.redact()`.

### 6. Unified Control API, Web UI, Herdr Mod, Messengers & MCP

- **Service layer (`autofixer/control/service.py`)**: pure Python typed methods (`get_status`, `list_projects`, `list_runs`, `get_run`, `get_run_diff`, `pause`, `resume`, `cancel_run`, `approve`, `reject`, `release_quarantine`, `submit_intake`, `list_ideas`, `subscribe_events`). Enforces token scopes (`read`, `intake`, `control`) and `idempotency_key` deduplication via SQLite.
- **HTTP transport (`autofixer/control/http.py`)**: minimal stdlib/ASGI server serving `/api/v1/*`, `/openapi.json`, `/api/v1/events` (SSE), and static assets from `autofixer/control/web/` on one port (bound to `127.0.0.1` by default, configurable to Tailscale IP). Zero external frontend build pipeline required for MVP (clean vanilla JS/ESM + CSS dashboard consuming `/api/v1/*` and `EventSource`).
- **MCP server (`autofixer/control/mcp.py`)**: thin JSON-RPC 2.0 stdio/HTTP MCP adapter exposing Service API methods as typed MCP tools with JSON Schema directly derived from Service API contracts.
- **Herdr client (`clients/herdr-mod/`)**: standalone optional `gpui-kit` JS mod using `fetch()` against `AUTOFIXER_CONTROL_URL` with a bearer token for sidebar status, pause toggle, and quick approve/reject actions.
- **Messengers (`autofixer/messengers/`)**: Telegram long-polling/webhook adapter enforcing `allowed_user_ids` / `allowed_chat_ids` allowlist; routes commands (`/status`, `/pause`, `/resume`, `/idea`, `/task`) and inline approval callbacks directly into `ControlService`.

### 7. Clean Migration from Legacy Prototype

- **Preserve & generalize**: `receipts.py` -> `core/receipts.py`, `sensitive.py` -> `core/security.py`, `worker/lease.py` + `infra/` -> `core/lease.py` + `docker/keeper/`, `worker/author.py` + `worker/harness.py` + `worker/executor.py` -> `llm/`, `worker/repository.py` + `worker/workspace.py` -> `vcs/`, `vibe_client.py` + `worker/vibe.py` -> `trackers/vibe.py` (with configurable endpoint/auth), `journal.py` -> `observability/journal.py` + `observability/sinks/clickhouse.py`.
- **Remove completely from repository**: `cases.py`, `repair_cases.py`, `reporting.py`, `worker/checker.py`, `worker/code.py`, `worker/edits.py`, `worker/extract.py`, `worker/general.py`, `worker/checker.toml`, `worker/examples.json`, `worker/guards.json`, `worker/preview.py`, `worker/watch.py`, and all internal company URLs/paths (including the local path reference in `AGENTS.md` before public push).
- **Testing & QA in Docker**: `docker/test.compose.yaml` + `check.sh` runs unit/integration tests on synthetic temporary Git repos, fake LLM/tracker/runner doubles, plus `ruff` and static type checks (`mypy`/`pyright` when image includes them or stdlib-clean verification).

## Risks / Trade-offs

- **[Scope size across 3 echelons]** -> Mitigated by structuring `tasks.md` into 3 strictly sequential, independently verifiable echelons (Echelon 1: Core Multi-Repo Platform + Cleanup; Echelon 2: Triage, Features, Log Monitors, Remote/Plugin Runners, PR/Rework, Self-Repair; Echelon 3: Web UI, Messengers, MCP, Herdr Mod, Optional Telemetry Sinks). Each echelon ends with passing Docker checks.
- **[Non-atomic Git publication across N repos]** -> Mitigated by two-phase `commit-tree` -> durable `publishing` receipt -> `update-ref` with per-repo digest verification on `resume()` and explicit quarantine reporting on mid-flight drift.
- **[VPN misconfiguration leaking direct LLM requests]** -> Mitigated by explicit `vpn_sidecar` network namespace isolation (kill-switch) and mandatory fail-closed `preflight()` when `require_vpn = true`.
- **[Log monitor alert storms flooding boards/budgets]** -> Mitigated by normalized fingerprinting, SQLite-backed active/cooldown deduplication, per-hour storm circuit breaker, mandatory PII redaction, and optional `confirm` mode.
- **[Self-repair weakening safety invariants]** -> Mitigated by running exclusively on a separate clone, executing a frozen base security/test suite from outside the edited tree, and forbidding auto-deploy or self-restart.
- **[Stdlib-only vs external Python packages in Docker]** -> Using Python 3.13 stdlib for core + SQLite + HTTP/SSE/MCP keeps the base image tiny, deterministic, and zero-dependency; optional extras (like `ruff`/`mypy` in dev/test image or `sentry-sdk`) stay strictly optional and guarded.

## Migration Plan

1. Execute **Echelon 1**: create `autofixer/`, `docker/`, `examples/`, migrate reusable primitives without any internal URLs or domain logic, delete legacy root/worker files, update `check.sh` and `AGENTS.md`/`README.md`, verify zero internal references via automated repo-cleanliness test, and pass full Docker test suite. (Safe point for first public `git init` + push when user instructs.)
2. Execute **Echelon 2**: add triage/classification, large-repo explorer, feature HITL workflow, PR/rework hosting providers, remote runner + external oracle plugin contract, log monitors (`monitors/`), and `self-repair` mode with full synthetic integration tests in Docker.
3. Execute **Echelon 3**: complete embedded Web UI, Telegram messenger gateway, MCP server adapter, standalone `clients/herdr-mod/`, and optional OTLP (Langfuse/Phoenix/Grafana) + ClickHouse + Sentry sinks with end-to-end contract tests in Docker.
