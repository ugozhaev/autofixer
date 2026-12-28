# Design: Telegram Mini App and Web Dialog Fixes

## Context

See `proposal.md` for motivation and scope. Existing architecture:
- `autofixer/control/http.py` serves `/`, `/app.js`, `/style.css`, `/openapi.json`, and `/api/v1/*` + SSE `/api/v1/events` authenticated via static `tokens: dict[str, TokenScope]`.
- `autofixer/control/web/` already implements the three-tab control panel (`Задачи` with queue priority/hold controls, `Проекты` with limits/services/sprints, `Расходы`, and task/project dialogs), currently desktop-oriented (`split-view` side-by-side) and requiring manual Bearer token entry.
- `autofixer/messengers/telegram.py` and `autofixer/messengers/base.py` run Telegram long-polling with `AUTOFIXER_TELEGRAM_BOT_TOKEN` and `AUTOFIXER_TELEGRAM_ALLOWED_USERS`.
- Reproducing web dialog failures against live `autofixer-control` confirmed that unrun queued tasks (`board_queue_items`, `attempts_count == 0`) return `404` on `GET /api/v1/tasks/{pid}/{key}/messages` and `500` (`'NoneType' object has no attribute 'get'`) on `POST .../messages` with `mode="chat"`.

## Goals / Non-Goals

**Goals:**
- Reuse the single embedded Web UI codebase for both desktop browsers and Telegram Mini App (zero duplicate frontend stacks, zero build steps, zero external JS frameworks).
- Make Telegram Mini App authentication cryptographically verifiable (`HMAC-SHA256` per Telegram WebApp specification), strictly allowlisted (`AUTOFIXER_TELEGRAM_ALLOWED_USERS`), fail-closed, and compatible with all existing `/api/v1/*` and SSE endpoints.
- Provide native-feeling mobile navigation inside Telegram (single-column list -> detail transitions, Telegram `BackButton`, full-screen modal sheets, sticky tabs, touch-friendly buttons).
- Fix backend unrun-task dialog crashes and Web UI dialog UX defects so dialogs work reliably across desktop browsers and Telegram.

**Non-Goals:**
- Embedding a local PTY / shell terminal (`herdr-core`) over public HTTP/WebSocket.
- Adding Node/npm build toolchains or third-party Python dependencies.
- Persisting external domains, tunnel tokens, or Telegram credentials inside the repository.

## Decisions

### 1. Telegram `initData` verification and short-lived session exchange
- **Decision:** Add a zero-dependency helper `verify_telegram_init_data(init_data, *, bot_token, allowed_user_ids, max_age_seconds=3600, now=None)` in `autofixer/control/http.py` (or `autofixer/control/telegram_auth.py`), and expose `POST /api/v1/auth/telegram` on `ControlHttpServer`.
- **Verification steps:**
  1. Reject immediately (`403`/`503`) if `bot_token` is empty or `allowed_user_ids` is empty (fail-closed).
  2. Parse `urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=False)` into dict; require non-empty `hash`, `auth_date`, and `user`.
  3. Compute `data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs) if k != "hash")`.
  4. Compute `secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()` and `expected = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()`. Compare with `hmac.compare_digest(expected, received_hash)`.
  5. Parse `auth_date` integer; reject if `now - auth_date > max_age_seconds` or `auth_date - now > 300`.
  6. Parse `user` JSON; extract `str(user["id"])`; reject with `403` if not in `allowed_user_ids`.
- **Session issuance:** Generate `secrets.token_urlsafe(32)`, store `(AuthContext(actor=f"tgapp:{user_id}", scope="control"), expires_at)` in an in-memory lock-protected dict on `ControlHttpServer` (TTL `43200s` / 12h, auto-pruned on access). `_authenticate()` checks both static `self.tokens` and live session tokens.
- **Alternative considered:** Sending raw `initData` on every request header. Rejected because `initData` expires after `max_age_seconds` while a user keeps the Mini App open for hours, and issuing a short-lived Bearer token seamlessly reuses existing `Authorization: Bearer` handling for both REST and SSE `/api/v1/events`.

### 2. Telegram Bot Mini App integration
- **Decision:** Introduce optional `webapp_url: str = ""` (read from `AUTOFIXER_TELEGRAM_WEBAPP_URL` in `autofixer/cli.py`), validated via `urlparse` to strictly require `scheme == "https"` and non-empty `netloc`.
- Extend `OutgoingReply` in `autofixer/messengers/base.py` with optional `webapp_buttons: tuple[tuple[str, str], ...] = ()` (label, https_url) alongside existing callback `buttons`.
- In `MessengerGateway._handle_admin_command`:
  - Add `/app` (and `/panel`) returning a `web_app` inline button when `webapp_url` is configured (or a clear config hint otherwise).
  - Include the `web_app` launch button on `/start` and `/help` when configured.
- In `TelegramBotAdapter`:
  - Build `inline_keyboard` rows supporting both `{"text": lbl, "callback_data": data}` and `{"text": lbl, "web_app": {"url": url}}`.
  - Add `configure_menu_button(webapp_url)` calling `setChatMenuButton` (`menu_button: {"type": "web_app", "text": "Панель", "web_app": {"url": webapp_url}}`) once on `run_polling` startup (best-effort, non-fatal warning on network error).

### 3. Backend unrun-task dialog fix (`autofixer/control/service.py`)
- **Decision:**
  - In `list_task_messages`: check both `self.store.list_runs_for_task(project_id, task_key, limit=1)` AND `self.store.get_board_queue_item(board_id, task_key)` (using `self.profiles[project_id].tracker.board_id` when available), matching `get_task_detail`.
  - In `post_task_message`: safely handle `detail["latest_run"] is None` (`latest_run = detail.get("latest_run") or {}`, `events = latest_run.get("events") or []`, `full_run = self.store.get_run(latest_run_id) if latest_run_id else None`). For `run_id` passed to `_run_dialog_chat`, fall back to `f"task-chat:{project_id}:{task_key}"` when `latest_run_id` is empty.

### 4. Mobile-first Web UI & Telegram Mini App UX (`autofixer/control/web/`)
- **Decision:**
  - `index.html`: Load `<script src="https://telegram.org/js/telegram-web-app.js"></script>` (safe no-op outside Telegram) and set `viewport-fit=cover` + `Cache-Control: no-cache` header in `http.py` for `/`, `/app.js`, `/style.css` so browsers/Telegram WebView never get stuck on stale JS.
  - `app.js`:
    - On boot, inspect `window.Telegram?.WebApp`. If `initData` is non-empty: call `tg.ready()`, `tg.expand()`, add `body.tg-webapp`, hide `.auth-bar`, exchange `initData` via `POST /api/v1/auth/telegram`, store session token in memory (not `localStorage`), and call `connect()`.
    - Parse URL query params (`?tab=tasks|projects|costs`, `?task=<project_id>/<task_key>`) and navigate automatically after initial load.
    - Track mobile detail view state (`body.mobile-detail-open`) so on viewports `<= 768px`, tapping a task/project card switches cleanly to the detail pane with a sticky `← К задачам` / `← К проектам` header and synchronizes `tg.BackButton` (closing modal first, then leaving detail view).
    - Fix Web UI dialogs:
      - Show clear validation hint if user clicks Send with empty text (instead of silent no-op).
      - Support `Ctrl+Enter` / `Cmd+Enter` in dialog textarea to submit (`chat` or `note`), keeping `Enter` for newlines.
      - Add safe clipboard fallback (`document.execCommand("copy")` textarea trick) when `navigator.clipboard` is unavailable over plain `http://`.
      - Do not wipe in-progress `state.modal` text on background `refreshAll()` / SSE events; keep modal independent and responsive (full-screen sheet on mobile).
- **Wiring in `autofixer/cli.py`:** Pass `telegram_bot_token=os.environ.get("AUTOFIXER_TELEGRAM_BOT_TOKEN", "")` and `telegram_allowed_users=...` into `ControlHttpServer` when running `autofixer control`.

## Risks / Trade-offs

- **[Public HTTPS exposure of Control API]** → Mitigation: `POST /api/v1/auth/telegram` verifies cryptographic `HMAC-SHA256` signature + `auth_date` window + strict `AUTOFIXER_TELEGRAM_ALLOWED_USERS` allowlist; all `/api/v1/*` routes remain authenticated; static HTML/JS contains zero private data or tokens.
- **[Telegram WebView caches old `/app.js`]** → Mitigation: Serve `/`, `/app.js`, and `/style.css` with `Cache-Control: no-cache, no-store, must-revalidate` in `ControlHttpServer`.
- **[HTTPS tunnel setup depends on operator environment]** → Mitigation: Keep tunnel/reverse-proxy strictly outside the repo (configurable via `AUTOFIXER_TELEGRAM_WEBAPP_URL` in `~/.config/autofixer/control.env`), and test locally/live via Tailscale Funnel or Cloudflare Quick Tunnel once the operator confirms which HTTPS mechanism to enable.
