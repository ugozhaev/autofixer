# Tasks: Service Availability Status on Panel and Project Linked Services

## 1. Echelon 1 — Generic Service Health Monitor & Probes

- [x] 1.1 Implement `autofixer/control/health.py` (`ServiceHealthMonitor`) with automatic service discovery from loaded `ProjectProfile` list + optional network/observability config, deduplication across shared endpoints, read-only probes (`vibe`, `github`, `forgejo`, `bitbucket`, `mcp`, `docker`, `remote`, `proxy`, `clickhouse`), secret redaction, and thread-safe in-memory caching; verify discovery, probe status classification (`ok`/`auth_error`/`unreachable`/`error`), deduplication, and zero secret leakage in `tests/control/test_service_health.py`.

## 2. Echelon 2 — Control API & Background Refresh Wiring

- [x] 2.1 Wire `health_monitor` into `ControlService` (`autofixer/control/service.py`) to expose `get_services` and `check_services`, enrich `get_status`, `list_projects`, and `get_project_detail` with `services`, add `/api/v1/services` and `/api/v1/services/check` routes + OpenAPI entries in `autofixer/control/http.py`, and start the 60s background refresh thread in `autofixer/cli.py`; verify HTTP routes, scopes (`read` vs `control`), and per-project service mapping in `tests/control/test_control_api.py`.

## 3. Echelon 3 — Herdr Mod & Web UI Indicators + Verification

- [x] 3.1 Update `clients/herdr-mod/main.js` (and sync to `/home/user/.config/herdr-app/mods/autofixer-panel/main.js`) to render top-bar service availability pills (with tooltips and click-to-recheck), compact linked-service dots on project cards, and a full «Связанные сервисы» section with «Проверить» button in project detail; verify with `herdr-app check` and `herdr-app status`.
- [x] 3.2 Update `autofixer/control/web/{index.html,app.js,style.css}` to render top-bar service availability pills, project card service dots, and the «Связанные сервисы» detail section with «Проверить» button; verify with `node --check autofixer/control/web/app.js` and `tests/control/test_web_and_mcp.py`.
- [x] 3.3 Run full verification (`bash check.sh all`, `mypy`, `herdr-app check`, live `autofixer-control` restart and `/api/v1/services` smoke check) and confirm zero repo hygiene leaks.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive service-health-and-project-dependencies --yes` after verification passes and update `STATE.md`.
