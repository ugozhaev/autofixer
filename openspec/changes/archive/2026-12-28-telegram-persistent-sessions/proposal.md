# Proposal: Persistent Long-Lived Telegram Mini App Sessions

## Why

Telegram Mini App clients (especially Telegram Android) keep WebViews minimized/cached for hours or days and reuse the original `initData` (`auth_date`) across resume and page reloads, while `autofixer-control` restarts during runtime deployments and wipes its current in-memory session dictionary. As a result, operators hit `expired initData auth_date` or `401 unauthorized` interruptions and must manually close (`✕`) and relaunch the Mini App from the bot.

## What Changes

- **Persistent SQLite session store:** Replace the volatile in-memory session dict on `ControlHttpServer` with a SQLite-backed `web_sessions` table in `StateStore`, storing only `SHA-256` token hashes (never plaintext tokens), with configurable sliding TTL (default 30 days) and automatic expiry pruning.
- **HttpOnly cookie + Bearer dual session transport:** `POST /api/v1/auth/telegram` continues returning `{ok, token, scope, expires_at, user}` for API clients and also sets a persistent `HttpOnly; SameSite=Lax` (and `Secure` over HTTPS / reverse-proxy `X-Forwarded-Proto: https`) session cookie; `ControlHttpServer` accepts either `Authorization: Bearer` or the session cookie with CSRF safeguards on cookie-only `POST` requests.
- **Session-first Mini App boot and seamless restart recovery:** Add `GET /api/v1/auth/session` so the Web UI checks an existing valid cookie session before calling `POST /api/v1/auth/telegram` with `tg.initData`. Active Mini Apps survive `autofixer-control` restarts, WebView reloads, and stale `initData` without re-authenticating, while SSE reconnects automatically.
- **Live allowlist enforcement and explicit session revocation:** Every persistent Telegram session re-validates membership in `AUTOFIXER_TELEGRAM_ALLOWED_USERS` on each request, and operators can revoke sessions immediately via `POST /api/v1/auth/logout`, `POST /api/v1/auth/sessions/revoke` (`control` scope), or the offline CLI command `autofixer revoke-sessions`.
- **Fallback UX on true expiry:** If both the persistent cookie and `initData` are absent/expired, the Mini App displays a clear Russian prompt with a one-tap «Закрыть панель» (`tg.close()`) action.

### Out of Scope / Deferred

- Replacing static Bearer tokens (`AUTOFIXER_READ_TOKEN`, `AUTOFIXER_INTAKE_TOKEN`, `AUTOFIXER_CONTROL_TOKEN`) for Herdr, MCP, or desktop browser logins — those remain unchanged.
- Multi-device session management UI table in Web UI (CLI + `POST /api/v1/auth/sessions/revoke` + `POST /api/v1/auth/logout` cover revocation in this change).

## Capabilities

### New Capabilities

_(none — extends existing Control API and Mini App authentication capability)_

### Modified Capabilities

- `control-api-and-interfaces`: Update `Telegram Mini App initData authentication and short-lived session exchange` to persist hashed long-lived sliding-TTL sessions in SQLite with live allowlist enforcement, `HttpOnly` cookie transport with CSRF protection, session-check/logout/revocation endpoints, CLI revocation, and session-first Mini App boot / SSE reconnection in `Mobile-responsive Web UI and Telegram Mini App parity`.

## Impact

- `autofixer/observability/store.py`: New `web_sessions` table, indexes, and CRUD/prune/revoke/touch methods storing `SHA-256` token hashes only.
- `autofixer/control/http.py`: Persistent session issuance/lookup via `StateStore`, `HttpOnly` cookie issuance/refresh/clear, CSRF checks on cookie-only `POST`, `GET /api/v1/auth/session`, `POST /api/v1/auth/logout`, `POST /api/v1/auth/sessions/revoke`, and OpenAPI 3.1 updates.
- `autofixer/cli.py`: `AUTOFIXER_TELEGRAM_SESSION_TTL` wiring (default 30 days) and `autofixer revoke-sessions` CLI subcommand.
- `autofixer/control/web/app.js`: Session-first `bootApp()`, `credentials: "same-origin"` on REST & SSE, bounded SSE auto-reconnect, and `tg.close()` helper on expired auth.
- `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`: Full coverage of persistence across server restarts, hashed storage, sliding TTL, live allowlist revocation, CSRF rejection, logout/revoke endpoints, CLI revocation, and Web UI session-first assets.
