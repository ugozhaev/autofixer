# Proposal

## Why

`/home/user/dev/autofixer` was extracted from a single-project prototype and still carries hardcoded single-repo assumptions, domain-specific prompts/tests, and internal company URLs/paths that prevent publishing to the public repository (`github.com/ugozhaev/autofixer`) or running against arbitrary projects. We need a clean, universal, multi-repo autonomous development and repair platform that safely operates across heterogeneous Git hosts, issue boards, servers, LLM providers (with built-in VPN/proxy routing), log monitors, messengers, and a unified control plane.

## What Changes

- **BREAKING**: Replace the legacy flat root scripts (`cases.py`, `repair_cases.py`, `reporting.py`, `vibe_client.py`, `journal.py`) and `worker/` monolith with a clean Python package `autofixer/` separated into cohesive layers (`core`, `vcs`, `trackers`, `monitors`, `triage`, `llm`, `runners`, `workflows`, `control`, `messengers`, `observability`).
- **BREAKING**: Remove all internal URLs, internal config paths, and single-project domain fixtures (`checker.toml`, `examples.json`, `guards.json`, `edits.py`, `general.py`, `code.py`, `checker.py`, `extract.py`) so the repository is clean and ready for public open-source hosting. External project profiles, credentials, VPN configs, and custom oracle plugins live strictly outside the `autofixer` repository.
- Introduce a **multi-repo project model** (`1 project = N repositories`, single repo as `N = 1`) with `<repo_alias>/<path>` addressing, coordinated read-only snapshots, two-phase local branch publication (`repair/<key>-v<version>`), and optional draft PR/MR delivery (Bitbucket, GitHub, Forgejo) with review-rework loops.
- Introduce **tracker-agnostic parallel polling** (`TrackerAdapter` for Vibe, GitHub Issues, Forgejo/Gitea Issues) backed by internal lease coordination, a unified **triage & classification pipeline** (project routing on shared boards, work type, complexity, escalation), and a **log/error monitoring intake** (`monitors/`) with deduplication, anti-storm thresholds, and PII/secret sanitization.
- Introduce **per-project LLM routing & escalation**, **separate executor and stronger reviewer** (reviewing a unified multi-repo diff), **cost/concurrency budgets & kill-switch**, and **first-class VPN/proxy transport** (`proxy` and `vpn-sidecar` with fail-closed `preflight`) exclusively for the `author` container while keeping `candidate` strictly `network_mode: none`.
- Support **standard Docker test runners**, **external oracle plugins**, **remote runners**, read-only exploration of large repos, and workflows for **bugfix**, **feature** (with human-in-the-loop plan approval), **chore**, **research**, and **self-repair** (isolated copy, no auto-deploy or self-weakening).
- Build a unified **Service API -> HTTP `/api/v1` + OpenAPI 3.1 + SSE Control API**, an embedded **Web UI** control panel, a **messenger adapter layer** (whitelist auth, commands, status, idea-to-ticket intake), an **MCP server adapter**, and an optional lightweight **`herdr-app` desktop mod** client.
- Replace the hardcoded ClickHouse logger with **zero-dependency observability by default** (sanitized JSON logs to `stdout` + SQLite WAL journal/state with durable spool) plus optional sinks for **ClickHouse**, **OTLP** (Langfuse v3 / Phoenix / Grafana), and **Sentry**.

## Capabilities

### New Capabilities
- `project-profiles`: External trusted multi-repo project profiles, schema validation, path/delivery/autonomy/budget policies, and repository isolation rules.
- `multi-repo-vcs`: Coordinated multi-repo read-only workspaces, `<repo_alias>/<path>` patching, two-phase `commit-tree`/`update-ref` publication with crash recovery, and optional draft PR/MR delivery & rework handling across Bitbucket, GitHub, and Forgejo.
- `trackers-and-intake`: Tracker-agnostic board adapters with parallel polling and lease ownership, unified triage (project/type/complexity classification and messenger formalization), and log/error monitoring auto-ticketing with fingerprinting, anti-storm controls, and sanitization.
- `llm-routing-and-vpn`: Isolated `author` execution, per-project model policies, complexity-based tiering and escalation, separate stronger reviewer, cost/rate budgets and kill-switch, and built-in VPN/proxy routing (`proxy` and `vpn-sidecar`) with fail-closed preflight.
- `candidate-runners-and-workflows`: Offline `candidate` verification (`network_mode: none`), standard Docker test runner, external oracle plugin contract, remote runner abstraction, large-repo read-only exploration, and workflows (`bugfix`, `feature`, `chore`, `research`, `self-repair`).
- `control-api-and-interfaces`: Unified Command/Query Service API, HTTP `/api/v1` + OpenAPI 3.1 + SSE Control API with scoped auth, embedded Web UI control panel, messenger gateway, MCP server adapter, and thin `herdr-app` mod client contract.
- `observability-and-sanitization`: Sanitized structured JSON logging, SQLite WAL append-only event journal and durable spool, PII/secret redaction across all boundaries, and optional ClickHouse, OTLP (Langfuse/Phoenix/Grafana), and Sentry sinks.

### Modified Capabilities
<!-- No existing main specs yet -->

## Impact

- **Codebase**: Full reorganization into `autofixer/`, `docker/`, `examples/`, and `tests/`; legacy `worker/` and root domain modules removed after migrating reusable infrastructure (atomic receipts, lease coordinator, PII detector, container provider adapters, git plumbing).
- **Docker & Runtime**: Compose files moved to `docker/` with neutral service names (`autofixer-author`, `autofixer-candidate`, `autofixer-vpn`, `autofixer-keeper`, `autofixer-checks`); all test/lint/type checks run via `bash check.sh`.
- **External Systems**: Connects externally to user-configured Git hosts, issue trackers, LLM providers (optionally over VPN/proxy), log sources, messengers, and optional telemetry sinks — zero credentials or internal endpoints stored in the repository.
- **Deferred / Out of Scope**: Automatic merging of PRs, automatic production deployment/self-restart in self-repair mode, and hosting private company profiles inside this repository.
