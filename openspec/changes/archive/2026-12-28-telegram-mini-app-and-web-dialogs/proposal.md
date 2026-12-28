# Proposal: Telegram Mini App and Web Dialog Fixes

## Why

Managing tasks, queue priorities, approvals, project budgets, service health, and costs through text commands and inline buttons in a Telegram bot is cumbersome and cannot match the information density of the Herdr panel or Web UI. Meanwhile, Web UI task dialogs currently fail on unrun queued tasks (`404` on `GET .../messages`, `500` on `mode="chat"`) and lack mobile-friendly UX needed inside Telegram.

## What Changes

- **Telegram WebApp authentication (`POST /api/v1/auth/telegram`):** Verify Telegram Mini App `initData` HMAC-SHA256 signatures using `AUTOFIXER_TELEGRAM_BOT_TOKEN`, enforce `auth_date` freshness (`<= 3600s`) and strict `user.id` membership in `AUTOFIXER_TELEGRAM_ALLOWED_USERS`, and issue short-lived in-memory `control`-scoped session tokens (`tgapp:<user_id>`) usable by all `/api/v1/*` and SSE endpoints without exposing static Bearer tokens.
- **Telegram Bot Mini App launch points:** Support `AUTOFIXER_TELEGRAM_WEBAPP_URL` (strictly `https://`) in `autofixer telegram`, registering a persistent `web_app` Chat Menu Button (`Панель`) on startup, adding `/app` (and `/panel`) plus a `web_app` launch button in `/start` / `/help`, and attaching deep-link `?task=<project_id>/<task_key>` buttons where applicable.
- **Mobile-first Web UI & Telegram Mini App adaptation:** Reuse the embedded Web UI (`/`, `/app.js`, `/style.css`) with optional Telegram WebApp SDK (`telegram-web-app.js`), auto-login via `initData` (hiding the manual Bearer input inside Telegram), Telegram `BackButton` integration, deep-link routing (`?task=...`, `?tab=...`), and single-column mobile navigation (`Задачи` | `Проекты` | `Расходы`, full-screen detail & modal sheets) delivering full parity with the Herdr panel.
- **Fix Web UI & backend task/project dialogs:** Fix `ControlService.list_task_messages` and `post_task_message` to support unrun queued tasks (`board_queue_items`, `latest_run is None`) without `404`/`500`, and fix Web UI dialog UX (explicit empty/error feedback, `Ctrl+Enter` send, safe non-HTTPS clipboard fallback, reliable scroll and mobile modal layout).
- **HTTPS deployment guidance (external to repo):** Document operator setup for exposing `autofixer-control` over trusted HTTPS (Tailscale Funnel or Cloudflare Quick Tunnel / reverse proxy) without storing domains or credentials in the repository.

## Out of Scope / Deferred

- Browser-embedded interactive local shell / PTY terminal streaming (`herdr-core` WebSocket bridge) — remains in Herdr Desktop for this phase and can be designed separately if remote shell execution over public HTTPS is desired.
- Hardcoding any public domain, reverse-proxy host, or bot credentials inside this repository.

## Capabilities

### New Capabilities

- (none — extends `control-api-and-interfaces`)

### Modified Capabilities

- `control-api-and-interfaces`: Add Telegram Mini App `initData` HMAC authentication (`POST /api/v1/auth/telegram`), Telegram bot `web_app` launcher/menu button (`AUTOFIXER_TELEGRAM_WEBAPP_URL`), mobile-responsive Telegram Mini App Web UI parity, and unrun-task support in task dialogs.

## Impact

- `autofixer/control/http.py`: Add Telegram `initData` HMAC verifier, short-lived session token registry, and `POST /api/v1/auth/telegram` endpoint (plus OpenAPI spec entry).
- `autofixer/control/service.py`: Allow `list_task_messages` and `post_task_message` on unrun queued tasks (`board_queue_items`) with safe `latest_run is None` handling.
- `autofixer/messengers/base.py`, `autofixer/messengers/telegram.py`, `autofixer/cli.py`: Wire `AUTOFIXER_TELEGRAM_WEBAPP_URL`, `setChatMenuButton`, `/app` command, and `web_app` inline buttons.
- `autofixer/control/web/index.html`, `autofixer/control/web/app.js`, `autofixer/control/web/style.css`: Add Telegram WebApp SDK bootstrap, auto-auth, `BackButton`, deep-linking, responsive mobile layout, and dialog UX fixes.
- `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`, `tests/messengers/test_messengers.py`: Cover `initData` verification (valid, bad signature, expired, unauthorized user, session TTL), bot `web_app` commands/menu button, unrun task dialogs, and Mini App static assets.
