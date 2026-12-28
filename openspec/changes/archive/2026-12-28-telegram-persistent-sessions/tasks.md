# Tasks

## 1. Echelon 1 — SQLite `web_sessions` Store & Control HTTP Persistent Auth

- [x] 1.1 Add `web_sessions` table and indexes to `SCHEMA_SQL` in `autofixer/observability/store.py` along with `create_web_session`, `get_active_web_session`, `touch_web_session` (throttled sliding TTL), `revoke_web_session`, and `revoke_web_sessions` storing `SHA-256` token hashes only; verify with unit tests in `tests/control/test_control_api.py` checking hashed-only persistence, expiry pruning, sliding TTL throttle, and revocation.
- [x] 1.2 Update `ControlHttpServer` in `autofixer/control/http.py` to issue/validate Telegram sessions via `StateStore` (default `telegram_session_ttl=2592000`), set/refresh/clear the `autofixer_tg_session` `HttpOnly; SameSite=Lax` cookie (`Secure` when `X-Forwarded-Proto: https` or `Forwarded: proto=https`), enforce live `telegram_allowed_users` checks and CSRF guards on cookie-only `POST` mutations, add `GET /api/v1/auth/session`, `POST /api/v1/auth/logout`, and `POST /api/v1/auth/sessions/revoke` plus OpenAPI 3.1 paths; verify via Docker tests in `tests/control/test_control_api.py` covering persistence across server restart, cookie + Bearer auth, sliding TTL, live allowlist removal, CSRF rejection, logout, and scoped revocation.

## 2. Echelon 2 — CLI Wiring & Offline Session Revocation

- [x] 2.1 Wire `AUTOFIXER_TELEGRAM_SESSION_TTL` (default `2592000`) into `ControlHttpServer` and add `autofixer revoke-sessions [--execution] [--state-dir] [--user-id]` CLI subcommand in `autofixer/cli.py`; verify via Docker tests in `tests/control/test_control_api.py` confirming offline CLI revocation invalidates active sessions in SQLite.

## 3. Echelon 3 — Session-First Mini App Boot, SSE Reconnect & Full Verification

- [x] 3.1 Update `autofixer/control/web/app.js` to probe `GET /api/v1/auth/session` with `credentials: "same-origin"` before falling back to `POST /api/v1/auth/telegram`, support cookie-authenticated REST/polling/SSE (`hasAuth()`), add bounded SSE auto-reconnect after server restarts, and render an actionable close button (`tg.close()`) when both session cookie and `initData` are expired; update `tests/control/test_web_and_mcp.py` to assert `/api/v1/auth/session` and `credentials` handling, and verify with `node --check autofixer/control/web/app.js` and `tests/control/test_web_and_mcp.py` in Docker.
- [x] 3.2 Run full Docker verification suite (`bash check.sh all`, including `tests/test_repo_hygiene.py`), confirm all 123+ tests pass cleanly, and update `STATE.md` (<= 100 lines).

## Workflow follow-up

- Archive the completed change via `openspec archive telegram-persistent-sessions --yes` once all tasks pass verification.
- On explicit operator request, commit/push to `origin/main` and deploy to `~/.local/share/autofixer/runtime` via `autofixer deploy-runtime`.
