# Design: Service Availability Status on Panel and Project Linked Services

## Context

See `proposal.md` for motivation. Each `ProjectProfile` already declares its external dependencies:
- `tracker` (`type`: `vibe` | `github` | `forgejo`, `endpoint`, `repo`, `token_env`, `board_id`)
- `repos[*].delivery` (`mode`: `draft_pr` | `local_only`, `provider`: `bitbucket` | `forgejo` | `github`, `endpoint`, `token_env`)
- `mcp_servers` (`name`, `url`, `auth_env`, `auth_json_path`, `auth_json_field`)
- `runner` (`kind`: `docker` | `remote` | `plugin`, `remote_url`, `remote_token_env`)
- `monitors` (`name`, `source`, `endpoint`, `token_env`)
- Global config (`models.toml` `network` proxy/VPN, `execution.toml` `observability.clickhouse`).

## Goals / Non-Goals

**Goals:**
- Provide instant, non-blocking visibility of external service availability in the top panel and per-project detail views.
- Distinguish authentication errors (`auth_error`: HTTP 401/403 or missing credentials) from network/service outages (`unreachable`: DNS/connection/timeout) and generic errors (`error`).
- Deduplicate probes across projects sharing the same service endpoint (e.g. multiple projects sharing one Vibe endpoint are probed once, not N times).

**Non-Goals:**
- Mutating external services or running write operations during health checks (strictly read-only probes).
- Blocking HTTP read endpoints (`GET /api/v1/status`, `GET /api/v1/projects`) on live network calls.

## Decisions

### 1. Service Discovery & Probe Engine (`autofixer/control/health.py`)
- Define immutable `ServiceDescriptor(id, name, kind, target_hint, projects)` and `ServiceStatus(id, name, kind, status, detail, latency_ms, checked_at, projects)`.
- `kind` values: `"tracker"`, `"hosting"`, `"mcp"`, `"runner"`, `"monitor"`, `"network"`, `"observability"`.
- `status` values: `"ok"`, `"auth_error"`, `"unreachable"`, `"error"`, `"unknown"`.
- **Deduplication key:**
  - Trackers: `f"tracker:{t.type}:{t.endpoint or t.repo or t.board_id}"` → display name `Vibe` / `GitHub` / `Forgejo` (with host suffix only if multiple distinct endpoints of the same tracker type exist).
  - Hosting: `f"hosting:{provider}:{endpoint}"` → display name `Bitbucket` / `Forgejo` / `GitHub`.
  - MCP servers: `f"mcp:{m.name}"` → display name `m.name`.
  - Runner: `runner:docker` (`Docker`) or `f"runner:remote:{url}"`.
  - Monitors with HTTP endpoint: `f"monitor:{m.name}"`.
  - Optional global services: `network:proxy` (`Proxy/VPN`) if `network.mode == "proxy"` or `healthcheck_url` is set; `observability:clickhouse` (`ClickHouse`) if enabled.
- **Probe implementations (injectable transport for offline Docker unit tests, 4s timeout each, executed concurrently via `ThreadPoolExecutor(max_workers=6)`):**
  - `vibe`: resolve auth via `resolve_vibe_authorization`; send MCP JSON-RPC `initialize` POST (`Accept: application/json, text/event-stream`). HTTP 200 with valid JSON/SSE → `ok`; HTTP 401/403 or missing token → `auth_error`; `URLError`/timeout → `unreachable`; other HTTP → `error`.
  - `github`: `GET {endpoint or https://api.github.com}/rate_limit` with optional `Authorization: Bearer ...` (`token_env` or `AUTOFIXER_GITHUB_TOKEN`). HTTP 200 → `ok`; 401/403 → `auth_error`; `URLError` → `unreachable`.
  - `forgejo`: `GET {endpoint}/api/v1/user` (with `~/.netrc` / `token_env`) or `/api/v1/version` if unauthenticated. HTTP 200 → `ok`; 401/403 → `auth_error`; `URLError` → `unreachable`.
  - `bitbucket`: resolve `~/.netrc` (`api.bitbucket.org` / `bitbucket.org`) or `token_env` → `GET https://api.bitbucket.org/2.0/user`. HTTP 200 → `ok`; 401/403 or missing creds → `auth_error`; `URLError` → `unreachable`.
  - `mcp`: resolve auth header (`auth_env` or `auth_json_path`) → send JSON-RPC `initialize` POST. HTTP 200 → `ok`; 401/403 → `auth_error`; `URLError` → `unreachable`.
  - `docker`: check `docker info --format '{{.ServerVersion}}'` (3s subprocess timeout) → `ok` / `unreachable`.
  - `proxy`: TCP connect check to proxy host:port (converting `host.docker.internal` to `127.0.0.1` when running on host) → `ok` / `unreachable`.
  - `clickhouse`: `GET {endpoint}/ping` → `ok` / `unreachable`.
- **Caching & background refresh:**
  - `ServiceHealthMonitor` stores the latest snapshot in memory protected by `threading.Lock`.
  - `autofixer control` starts a daemon thread running an immediate initial probe on startup and refreshing every `60s` thereafter.
  - `GET /api/v1/status`, `GET /api/v1/projects`, and `GET /api/v1/services` return the cached snapshot instantaneously (never blocking on network).
  - `POST /api/v1/services/check` runs `refresh(project_id=...)` synchronously and returns the updated snapshot.

### 2. Control API & Serialization (`autofixer/control/service.py`, `http.py`)
- `ControlService` accepts optional `health_monitor: ServiceHealthMonitor | None = None`.
- `get_status()` adds `"services": [...]` containing all trackers plus global infrastructure (`network`, `observability`) and any currently non-`ok` service so the top bar always surfaces both trackers (e.g. `Vibe`, `GitHub`) and any broken dependency.
- `_serialize_project()` adds `"services": [...]` containing all services linked to `p.id` (ordered: tracker first, then hosting, MCP, monitors, runner).
- New routes:
  - `GET /api/v1/services` (`read`) → `{"services": [...], "by_project": {...}, "checked_at": "..."}`
  - `POST /api/v1/services/check` (`control`, optional `{"project_id": "..."}`) → triggers refresh and returns updated snapshot.

### 3. UI Presentation (Herdr mod & Web UI)
- **Top panel header:** Compact service status pills (colored dot + short name, e.g. `● Vibe`, `● GitHub`; red for `auth_error`/`unreachable`/`error`, green for `ok`, muted for `unknown`). Hovering shows exact status + detail (`HTTP 401`, latency, relative check time); clicking triggers `POST /api/v1/services/check` and refreshes.
- **Projects tab cards:** Compact row of linked service badges (`● Vibe`, `● Bitbucket`, `● Forgejo`, `● th-vk-mcp`, `● Docker`) with status color and tooltip.
- **Project detail view:** Dedicated **«Связанные сервисы»** card with a **«Проверить»** button and one row per linked service showing status dot, name, kind badge, status label (`OK` / `Auth` / `Недоступен` / `Ошибка`), detail, and latency in ms.

## Risks / Trade-offs

- **Rate limiting or slow endpoints** → 60s cache TTL, deduplication across projects, 4s hard timeout per probe, concurrent execution in background thread.
- **Host vs Docker networking for `proxy_url`** (`host.docker.internal:7890`) → On host (`autofixer-control` runs via systemd), resolve `host.docker.internal` to `127.0.0.1` for the proxy TCP probe so it accurately reflects the local proxy port.
- **Secret exposure in probe errors** → Apply `redact_text(...)` to every error detail and never return URLs with embedded credentials or auth headers.
