# Design: Persistent Long-Lived Telegram Mini App Sessions

## Context

See `proposal.md` for motivation and scope. Current state in the codebase:
- `autofixer/observability/store.py` (`StateStore`) manages the WAL-mode SQLite database (`state.db`) with idempotent `CREATE TABLE IF NOT EXISTS` migrations and a thread lock (`self._lock`).
- `autofixer/control/http.py` (`ControlHttpServer`) currently stores Telegram Mini App sessions in an in-memory dictionary `self._sessions: dict[str, tuple[AuthContext, float]]` (TTL `43200s`), authenticating requests strictly via `Authorization: Bearer <token>`.
- `autofixer/control/web/app.js` boots Telegram Mini Apps by unconditionally posting `tg.initData` to `POST /api/v1/auth/telegram`, stores the returned token only in a JS variable (`sessionToken`), gates polling on `token()`, and does not reconnect SSE (`/api/v1/events`) when the server restarts.
- `autofixer/cli.py` constructs `ControlHttpServer` from environment variables (`AUTOFIXER_TELEGRAM_BOT_TOKEN`, `AUTOFIXER_TELEGRAM_ALLOWED_USERS`, `AUTOFIXER_TELEGRAM_AUTH_MAX_AGE`).

## Goals / Non-Goals

**Goals:**
- Persist Telegram Mini App sessions in `StateStore` (`web_sessions`) so sessions survive `autofixer-control` restarts, runtime deployments, WebView minimization, and page reloads without re-submitting stale `initData`.
- Never store plaintext session tokens at rest in SQLite (store `SHA-256` hex digests only).
- Support both `HttpOnly` cookie transport (for seamless browser/WebView persistence) and `Authorization: Bearer` (for backward compatibility with existing API callers and tests), with CSRF protection on cookie-only `POST` mutations.
- Re-enforce live `AUTOFIXER_TELEGRAM_ALLOWED_USERS` membership on every request and support instant revocation via HTTP and offline CLI.
- Keep desktop manual Bearer token UX, Herdr mod, and MCP clients completely unchanged.

**Non-Goals:**
- Persisting static operator Bearer tokens (`AUTOFIXER_READ_TOKEN`, `AUTOFIXER_INTAKE_TOKEN`, `AUTOFIXER_CONTROL_TOKEN`) in SQLite.
- Introducing third-party JWT/session libraries or external session stores (Redis, etc.).
- Changing `telegram-mini-app` `initData` HMAC-SHA256 verification semantics (it remains the cryptographic proof for initial session creation).

## Decisions

### 1. SQLite `web_sessions` Schema & Hashed Token Storage (`autofixer/observability/store.py`)
- **Decision:** Add `web_sessions` to `SCHEMA_SQL` in `StateStore`:
  ```sql
  CREATE TABLE IF NOT EXISTS web_sessions (
      token_hash TEXT PRIMARY KEY,
      user_id TEXT NOT NULL,
      actor TEXT NOT NULL,
      scope TEXT NOT NULL,
      created_at REAL NOT NULL,
      last_seen_at REAL NOT NULL,
      expires_at REAL NOT NULL,
      revoked_at REAL
  );
  CREATE INDEX IF NOT EXISTS idx_web_sessions_user ON web_sessions(user_id, revoked_at);
  CREATE INDEX IF NOT EXISTS idx_web_sessions_exp ON web_sessions(expires_at);
  ```
- **Methods on `StateStore`:**
  - `create_web_session(*, token_hash: str, user_id: str, actor: str, scope: str, now_ts: float, expires_at: float) -> dict[str, Any]` (also opportunistically prunes rows where `expires_at <= now_ts` or `revoked_at IS NOT NULL AND revoked_at <= now_ts - 86400`).
  - `get_active_web_session(token_hash: str, *, now_ts: float) -> dict[str, Any] | None` (returns row only when `revoked_at IS NULL AND expires_at > now_ts`).
  - `touch_web_session(token_hash: str, *, now_ts: float, expires_at: float) -> None` (updates `last_seen_at` and `expires_at` only when `now_ts - last_seen_at >= 300`, avoiding write amplification on every 8s poll).
  - `revoke_web_session(token_hash: str, *, now_ts: float) -> int`
  - `revoke_web_sessions(*, user_id: str | None = None, now_ts: float) -> int`
- **Rationale:** SQLite WAL is already the authoritative state store shared across restarts, zero external dependencies are added, and storing `SHA-256(raw_token)` ensures a read-only leak of `state.db` cannot forge active sessions.
- **Alternative considered:** Stateless HMAC-signed cookies without DB state. Rejected because stateless tokens cannot be individually or globally revoked cleanly without adding a revocation table anyway, whereas `web_sessions` makes revocation trivial and auditable.

### 2. Dual Cookie + Bearer Authentication, Sliding TTL & CSRF Guard (`autofixer/control/http.py`)
- **Decision:**
  - Default `telegram_session_ttl: int = 2592000` (30 days; configurable via `AUTOFIXER_TELEGRAM_SESSION_TTL`, clamped to `>= 60`).
  - Cookie name: `autofixer_tg_session`.
  - `_is_secure_request(headers)`: returns `True` when `X-Forwarded-Proto` is `https` (case-insensitive) or `Forwarded` contains `proto=https` (Tailscale Funnel / reverse proxy terminates TLS and forwards to `127.0.0.1:8420`). When `True`, append `; Secure` to `Set-Cookie`.
  - `Set-Cookie` attributes: `autofixer_tg_session=<raw_token>; Path=/; HttpOnly; SameSite=Lax; Max-Age=<ttl>[; Secure]`.
  - `_authenticate_request(headers, *, is_mutation: bool) -> tuple[AuthContext | None, str | None, bool]` returning `(auth_ctx, raw_session_token_if_tg, used_cookie_only)`:
    1. If `Authorization: Bearer <token>` is present:
       - Check static `self.tokens` first (`http:<scope>`).
       - Otherwise compute `SHA-256(token)` and look up in `self.service.store.get_active_web_session(...)`.
       - Re-verify `self.telegram_bot_token` is non-empty and `row["user_id"] in self.telegram_allowed_users`.
    2. Else parse `Cookie` header via `http.cookies.SimpleCookie` for `autofixer_tg_session`:
       - Look up `SHA-256(cookie_val)` in `StateStore` and re-verify live allowlist.
       - If `is_mutation` (`POST`), enforce CSRF guard:
         - Reject with `403 Forbidden` if `Origin` header is present and its `netloc` (case-insensitive) does not match the request `Host` header.
         - Require `Content-Type` starting with `application/json` (except `POST /api/v1/auth/logout` with empty body where `Origin` check still applies).
    3. On valid `tgapp` session hit: call throttled `touch_web_session` (if `now - last_seen_at >= 300s`). When `GET /api/v1/auth/session` or a refreshed cookie hit extends expiry, emit refreshed `Set-Cookie` so the client cookie's `Max-Age` slides forward alongside SQLite.
- **New/Updated Endpoints (documented in `build_openapi_spec()`):**
  - `GET /api/v1/auth/session`: returns `200 {"authenticated": true, "actor": ..., "scope": ..., "user_id": ..., "expires_at": int}` (plus sliding `Set-Cookie` if cookie-backed and refreshed), or `401 {"error": "unauthorized"}`.
  - `POST /api/v1/auth/telegram`: unchanged request/response schema, persists hashed token in `StateStore`, and attaches `Set-Cookie`.
  - `POST /api/v1/auth/logout`: requires valid auth (cookie or Bearer); if `tgapp` session, revokes its `token_hash` in `StateStore`; always sets `Set-Cookie: autofixer_tg_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0[; Secure]` and returns `200 {"ok": true, "revoked": bool}`.
  - `POST /api/v1/auth/sessions/revoke`: requires `control` scope (accepts optional `{"user_id": "..."}`); revokes matching rows in `StateStore` and returns `200 {"ok": true, "revoked_count": int}`.

### 3. CLI Wiring & Offline Revocation (`autofixer/cli.py`)
- **Decision:**
  - Read optional `AUTOFIXER_TELEGRAM_SESSION_TTL` (integer seconds, default `2592000`) when starting `autofixer control` and pass `telegram_session_ttl` to `ControlHttpServer`.
  - Add `autofixer revoke-sessions [--execution <path>] [--state-dir <path>] [--user-id <id>]` opening `StateStore(state_dir / "state.db")`, calling `revoke_web_sessions`, and printing JSON `{"ok": true, "revoked_count": N, "user_id": ...}`.

### 4. Session-First Mini App Boot, Cookie Transport & SSE Reconnect (`autofixer/control/web/app.js`)
- **Decision:**
  - Track `cookieAuthenticated = false` alongside `sessionToken`; define `hasAuth = () => Boolean(token() || cookieAuthenticated)`.
  - Every `fetch(...)` to `/api/v1/*` and `/api/v1/events` includes `credentials: "same-origin"` and attaches `Authorization: Bearer <token>` only when `token()` is non-empty.
  - In `bootApp()` when `tg && tg.initData`:
    1. Call `tg.ready()`, `tg.expand()`, wire `BackButton`, add `body.tg-webapp`, `renderAll()`.
    2. First probe `GET /api/v1/auth/session` (`credentials: "same-origin"`).
       - If `200 OK`: set `cookieAuthenticated = true` and call `connect()` immediately (never sends `tg.initData`, so stale `auth_date` never triggers an error).
       - If `401`: fall back to `authenticateTelegram()` (`POST /api/v1/auth/telegram` with `credentials: "same-origin"`), which sets both `sessionToken` and the `HttpOnly` cookie, then call `connect()`.
    3. If `authenticateTelegram()` fails with `expired initData auth_date`, show a clear Russian banner with an inline «Закрыть панель» button invoking `tg.close()`.
  - In `api()`: on `401`, if `tgWebApp && tgWebApp.initData` and not retried yet, clear `sessionToken`/`cookieAuthenticated`, attempt `authenticateTelegram()` once, and retry.
  - In `startAutoRefresh()`: check `hasAuth()` instead of `token()`.
  - In `startSse()`: use `credentials: "same-origin"`, conditional `Authorization` header, and schedule a bounded reconnect (3s backoff, cleared on explicit abort/disconnect) if the stream closes or errors (e.g., during `autofixer-control` restart), refreshing state upon reconnect.

## Risks / Trade-offs

- **[Longer token lifetime if device is lost or compromised]** → Mitigation: `HttpOnly; SameSite=Lax; Secure` cookie cannot be read by JS; only `SHA-256` hashes are stored in `state.db`; live `AUTOFIXER_TELEGRAM_ALLOWED_USERS` check revokes access immediately on config removal; `POST /api/v1/auth/sessions/revoke` and `autofixer revoke-sessions` provide instant kill-switch.
- **[Reverse proxy without `X-Forwarded-Proto` header]** → Mitigation: Tailscale Funnel sets `X-Forwarded-Proto: https`; over local `http://127.0.0.1:8420` (tests/local dev), omitting `Secure` allows cookie testing without TLS while production Funnel always receives `Secure`.
- **[WebView drops cookies despite `Max-Age`]** → Mitigation: `POST /api/v1/auth/telegram` still returns `{token}` in JSON and keeps `sessionToken` in memory as a fallback, and `bootApp()` transparently falls back to `tg.initData` when `GET /api/v1/auth/session` returns `401`.
- **[SQLite write contention on frequent polling]** → Mitigation: Sliding TTL updates (`touch_web_session`) are throttled to at most once every 300 seconds per session, keeping normal reads lock-minimal.

## Migration Plan

1. Schema migration is additive (`CREATE TABLE IF NOT EXISTS web_sessions ...`) and applies automatically on `StateStore` initialization with zero downtime or data loss.
2. Existing tests and static Bearer clients remain fully backward-compatible (`POST /api/v1/auth/telegram` keeps returning `{ok, token, scope, expires_at, user}`).
3. After `deploy-runtime`, operators open the Mini App once to mint the persistent cookie; all subsequent restarts, reloads, and minimized resumes remain authenticated automatically.
4. Rollback is safe: reverting the commit leaves an unused `web_sessions` table in `state.db` with zero impact on prior code.
