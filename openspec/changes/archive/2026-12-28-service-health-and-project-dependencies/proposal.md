# Proposal: Service Availability Status on Panel and Project Linked Services

## Why

When an external dependency fails (for example, a tracker token expires with HTTP 401, a hosting API is unreachable, or a project MCP server drops), operators currently only discover it indirectly when polling stalls or a task fails. Surfacing live availability of shared services (such as Vibe/GitHub trackers) directly in the top control panel and showing every project's linked services inside the Projects tab makes outages and auth failures immediately visible.

## What Changes

- **Generic service health monitor (`autofixer/control/health.py`):**
  - Automatically discovers all configured external services from loaded project profiles, model network settings, and observability config (trackers such as Vibe/GitHub/Forgejo, PR hosting providers such as Bitbucket/Forgejo/GitHub, project MCP servers, candidate runner `docker`/`remote`, optional network proxy/VPN, and optional ClickHouse) with zero hardcoded internal URLs or credentials.
  - Performs fast, read-only, deduplicated probes with short timeouts, distinguishing `ok`, `auth_error` (HTTP 401/403 or missing token), `unreachable` (timeout/connection error), `error`, and `unknown`, recording latency and sanitized detail without ever exposing secrets.
  - Caches snapshots in memory with periodic background refresh (60s) in `autofixer-control` so `GET /api/v1/status` and `GET /api/v1/projects` remain non-blocking, plus supports on-demand refresh.
- **Control API extensions:**
  - Add `GET /api/v1/services` (`read` scope) and `POST /api/v1/services/check` (`control` scope, optional `project_id`) to inspect and refresh service availability.
  - Enrich `GET /api/v1/status` with global/tracker `services` summaries and enrich `GET /api/v1/projects` and `GET /api/v1/projects/{project_id}` with per-project linked `services`.
- **Herdr desktop mod & Web UI:**
  - Show compact service availability pills (e.g., Vibe, GitHub, plus any degraded service) directly in the top panel header with tooltips and click-to-recheck.
  - Show compact linked-service status badges on project cards in the Projects tab and a full **«Связанные сервисы»** block with status, error detail, latency, timestamp, and **«Проверить»** button in project detail view.

## Capabilities

### New Capabilities

(None — extends existing `control-api-and-interfaces` capability.)

### Modified Capabilities

- `control-api-and-interfaces`: Add cached read-only service availability monitoring (`GET /api/v1/services`, `POST /api/v1/services/check`, enriched `status`/`projects` payloads) and service status indicators in the top panel and Projects views of Herdr mod and Web UI.

## Impact

- **Backend:** `autofixer/control/health.py` (new), `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/cli.py`.
- **Clients:** `clients/herdr-mod/main.js` (and live copy), `autofixer/control/web/{index.html,app.js,style.css}`.
- **Security:** Read-only probes only; no credentials, tokens, or raw auth headers ever leave the host or enter API responses, logs, or UI tooltips; open-source repo stays free of internal domains.
- **Out of scope / Deferred:** Automatic credential rotation/re-login or mutating external host config files; alerting via Telegram on service flaps (can be added later on top of the same `ServiceHealthMonitor`).
