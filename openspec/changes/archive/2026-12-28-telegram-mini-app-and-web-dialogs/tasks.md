# Tasks: Telegram Mini App and Web Dialog Fixes

## 1. Echelon 1 — Unrun Task Dialog Fixes & Telegram initData Auth

- [x] 1.1 Fix `ControlService.list_task_messages` and `ControlService.post_task_message` in `autofixer/control/service.py` to support unrun queued tasks (`board_queue_items`, `latest_run is None`) without `404`/`500`; add unit test coverage in `tests/control/test_control_api.py` verifying `GET`/`POST` (`chat`, `note`, `note_and_requeue`) on unrun queued tasks.
- [x] 1.2 Implement Telegram Mini App `initData` HMAC-SHA256 verification, allowlist enforcement (`AUTOFIXER_TELEGRAM_ALLOWED_USERS`), short-lived in-memory session tokens, `POST /api/v1/auth/telegram` (plus OpenAPI entry and `Cache-Control: no-cache` on static Web UI assets) in `autofixer/control/http.py` and wire env vars in `autofixer/cli.py`; verify valid, tampered, expired, unauthorized-user, and unconfigured cases in `tests/control/test_control_api.py`.

## 2. Echelon 2 — Telegram Bot Mini App Launcher & Menu Button

- [x] 2.1 Extend `OutgoingReply` and `MessengerGateway` in `autofixer/messengers/base.py`, `TelegramBotAdapter` in `autofixer/messengers/telegram.py`, and `autofixer telegram` in `autofixer/cli.py` to read `AUTOFIXER_TELEGRAM_WEBAPP_URL` (strictly `https://`), register the `Панель` chat menu button (`setChatMenuButton`) on startup, add `/app` (and `/panel`) plus `web_app` inline launch buttons in `/start`/`/help`; verify HTTPS validation, menu button call, and inline `web_app` markup in `tests/messengers/test_messengers.py`.

## 3. Echelon 3 — Mobile-Responsive Telegram Mini App & Web Dialog UX + Verification

- [x] 3.1 Update `autofixer/control/web/index.html`, `autofixer/control/web/app.js`, and `autofixer/control/web/style.css` to integrate `telegram-web-app.js`, auto-authenticate via `POST /api/v1/auth/telegram` (hiding manual token UI inside Telegram), support `?task=`/`?tab=` deep-links, wire Telegram `BackButton`, render single-column mobile navigation (`Задачи` | `Проекты` | `Расходы`, full-screen detail & modal sheets), and fix Web UI dialog UX (empty-input feedback, `Ctrl+Enter` send, safe non-HTTPS clipboard fallback); verify with `node --check autofixer/control/web/app.js` and assertions in `tests/control/test_web_and_mcp.py`.
- [x] 3.2 Run full verification (`bash check.sh all`, `mypy`, `node --check`), restart live `autofixer-control` and `autofixer-telegram` services, smoke-test unrun-task dialog + `/api/v1/auth/telegram`, and configure the operator's chosen HTTPS endpoint in `~/.config/autofixer/control.env` for live Telegram Mini App testing.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive telegram-mini-app-and-web-dialogs --yes` after verification passes and update `STATE.md`.
