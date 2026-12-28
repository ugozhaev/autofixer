## MODIFIED Requirements

### Requirement: Telegram Mini App initData authentication and short-lived session exchange
The Control HTTP API SHALL expose `POST /api/v1/auth/telegram` and `GET /api/v1/auth/session`. When configured with a bot token and operator allowlist, `POST /api/v1/auth/telegram` SHALL verify the `HMAC-SHA256` signature, `auth_date` freshness, and allowlist membership, persist a `SHA-256`-hashed `control`-scoped session (`actor = "tgapp:<user_id>"`) in SQLite with sliding TTL (default 30 days), return `{ok, token, scope, expires_at, user}`, and set an `HttpOnly; SameSite=Lax` cookie (`Secure` under HTTPS). Requests SHALL authenticate via Bearer or cookie, re-check live allowlist membership, and reject cross-site cookie-only `POST` mutations.

#### Scenario: Authorized Telegram user exchanges valid initData for session token
- **WHEN** an allowlisted Telegram user opens the Mini App and sends valid, non-expired `initData` to `POST /api/v1/auth/telegram`
- **THEN** the server stores only the `SHA-256` hash of the issued token in SQLite, returns HTTP `200` with the session token, expiry timestamp, and user summary, sets an `HttpOnly; SameSite=Lax` cookie (`Secure` under HTTPS), and authenticates subsequent `/api/v1/*`, `/api/v1/auth/session`, and `/api/v1/events` requests via either the Bearer token or the cookie

#### Scenario: Persistent session survives Control API restarts and stale initData
- **WHEN** `autofixer-control` restarts after issuing a Telegram Mini App session and the client later reloads with the persisted session cookie (even if `tg.initData` has an expired `auth_date`)
- **THEN** `GET /api/v1/auth/session` and `/api/v1/*` continue returning HTTP `200` with `control` scope without requiring fresh `initData`, and sliding activity refreshes the session expiry

#### Scenario: Removing user from allowlist immediately invalidates existing persistent sessions
- **WHEN** a user has an active unexpired persistent Telegram session in SQLite and their `user.id` is removed from `AUTOFIXER_TELEGRAM_ALLOWED_USERS` (or Telegram auth is disabled)
- **THEN** subsequent requests bearing that session token or cookie return HTTP `401` and cannot access `/api/v1/*`

#### Scenario: Cross-site cookie-only POST request is rejected
- **WHEN** a `POST /api/v1/*` request relies solely on the session cookie (no `Authorization: Bearer` header) and carries a mismatched `Origin` header or non-JSON `Content-Type`
- **THEN** the server rejects the request with HTTP `403` without executing the mutation

#### Scenario: Invalid signature, expired auth_date, or non-allowlisted user is rejected
- **WHEN** a client sends tampered `initData`, an `auth_date` outside the freshness window, or valid `initData` from a user ID outside `AUTOFIXER_TELEGRAM_ALLOWED_USERS`
- **THEN** the server returns HTTP `401` (bad/expired signature) or HTTP `403` (unauthorized user), logs the sanitized failure reason without secrets or PII, and issues no session token or cookie

#### Scenario: Endpoint fails closed when Telegram Mini App auth is not configured
- **WHEN** `POST /api/v1/auth/telegram` is called while no bot token or empty allowlist is configured on `autofixer-control`
- **THEN** the server returns HTTP `403` or `503` and issues no session token or cookie

### Requirement: Mobile-responsive Web UI and Telegram Mini App parity
The embedded Web UI (`/`, `/app.js`, `/style.css`) SHALL detect Telegram Mini App context (`window.Telegram.WebApp`), probe `GET /api/v1/auth/session` with `credentials: "same-origin"` before falling back to `POST /api/v1/auth/telegram`, support cookie-authenticated REST and auto-reconnecting SSE across server restarts, hide manual token inputs inside Telegram, support `?task=`/`?tab=` deep-links and `BackButton`, offer a `tg.close()` prompt when both cookie and `initData` expire, and adapt to single-column mobile navigation.

#### Scenario: Mini App auto-authenticates and adapts to mobile viewport
- **WHEN** an operator opens the embedded Web UI inside Telegram Mini App for the first time (no cookie yet) on a narrow screen
- **THEN** `GET /api/v1/auth/session` returns `401`, the client calls `WebApp.ready()` and `WebApp.expand()`, exchanges `initData` via `POST /api/v1/auth/telegram`, hides the manual Bearer token bar, renders single-column list-to-detail navigation with a back button, and remains fully usable in a regular desktop browser with manual Bearer token login

#### Scenario: Mini App resumes via persisted cookie without calling initData auth
- **WHEN** an operator reopens or reloads a minimized Telegram Mini App whose `HttpOnly` session cookie is still valid
- **THEN** the Web UI calls `WebApp.ready()` and `WebApp.expand()`, validates the session via `GET /api/v1/auth/session`, connects immediately without invoking `POST /api/v1/auth/telegram`, and keeps live updates running after server restarts via SSE reconnect

## ADDED Requirements

### Requirement: Persistent Telegram session logout and operator revocation
The Control HTTP API and CLI SHALL support explicit revocation of persistent Telegram sessions: `POST /api/v1/auth/logout` SHALL revoke the caller's active session and clear the cookie; `POST /api/v1/auth/sessions/revoke` (`control` scope) SHALL revoke all or user-scoped sessions; and `autofixer revoke-sessions` SHALL revoke matching sessions directly in SQLite offline.

#### Scenario: Operator revokes a single session via logout or all sessions via control endpoint
- **WHEN** an authenticated Mini App client calls `POST /api/v1/auth/logout` or a `control`-scoped client calls `POST /api/v1/auth/sessions/revoke`
- **THEN** the matching `web_sessions` rows are marked revoked in SQLite, `logout` emits an expired `Set-Cookie` header, and subsequent requests using any revoked token or cookie immediately return HTTP `401`

#### Scenario: Read-only token cannot revoke other sessions
- **WHEN** a client authenticated with a `read`-scoped token sends `POST /api/v1/auth/sessions/revoke`
- **THEN** the API returns HTTP `403` and revokes zero sessions

#### Scenario: Offline CLI revokes sessions directly in SQLite
- **WHEN** an operator runs `autofixer revoke-sessions` (optionally with `--user-id <id>`) against the state directory
- **THEN** all matching active `web_sessions` rows in `state.db` are marked revoked and subsequent `autofixer-control` startups reject those tokens with HTTP `401`
