## ADDED Requirements

### Requirement: Telegram Mini App initData authentication and short-lived session exchange
The Control HTTP API SHALL expose `POST /api/v1/auth/telegram` accepting Telegram Mini App `initData`. When Telegram Mini App auth is configured with a bot token and operator allowlist, the server SHALL verify the `HMAC-SHA256` signature using `HMAC_SHA256("WebAppData", bot_token)`, enforce `auth_date` freshness, verify that `user.id` belongs to the allowlist, and return a short-lived in-memory `control`-scoped Bearer session token (`actor = "tgapp:<user_id>"`).

#### Scenario: Authorized Telegram user exchanges valid initData for session token
- **WHEN** an allowlisted Telegram user opens the Mini App and sends valid, non-expired `initData` to `POST /api/v1/auth/telegram`
- **THEN** the server returns HTTP `200` with a short-lived Bearer token, expiry timestamp, and user summary, and subsequent `/api/v1/*` and `/api/v1/events` requests using that Bearer token succeed with `control` scope

#### Scenario: Invalid signature, expired auth_date, or non-allowlisted user is rejected
- **WHEN** a client sends tampered `initData`, an `auth_date` older than the freshness window, or valid `initData` from a user ID outside `AUTOFIXER_TELEGRAM_ALLOWED_USERS`
- **THEN** the server returns HTTP `401` (bad/expired signature) or HTTP `403` (unauthorized user) and issues no session token

#### Scenario: Endpoint fails closed when Telegram Mini App auth is not configured
- **WHEN** `POST /api/v1/auth/telegram` is called while no bot token or empty allowlist is configured on `autofixer-control`
- **THEN** the server returns HTTP `403` or `503` and issues no session token

### Requirement: Telegram bot Mini App launcher and persistent menu button
When `AUTOFIXER_TELEGRAM_WEBAPP_URL` is configured with an `https://` URL, the Telegram bot adapter SHALL configure a persistent `web_app` chat menu button (`Панель`) on startup and expose `/app` (alias `/panel`) and `/start` replies containing an inline `web_app` button opening the Mini App for authorized operators. Non-HTTPS URLs SHALL be rejected or ignored.

#### Scenario: Authorized operator invokes /app or opens menu button
- **WHEN** an allowlisted operator sends `/app` or `/start` in a private chat while `AUTOFIXER_TELEGRAM_WEBAPP_URL` is set to an `https://` URL
- **THEN** the bot replies with an inline `web_app` button pointing to the configured URL, and startup registers the chat menu button via `setChatMenuButton`

#### Scenario: Non-HTTPS webapp URL is refused
- **WHEN** `AUTOFIXER_TELEGRAM_WEBAPP_URL` is configured with a non-HTTPS scheme such as `http://` or `javascript:`
- **THEN** the bot does not attach `web_app` buttons or register a menu button

### Requirement: Mobile-responsive Web UI and Telegram Mini App parity
The embedded Web UI (`/`, `/app.js`, `/style.css`) SHALL detect Telegram Mini App context (`window.Telegram.WebApp`), automatically authenticate via `POST /api/v1/auth/telegram` without showing manual token inputs, support `?task=<project_id>/<task_key>` and `?tab=` deep-links, wire Telegram `BackButton` for detail/modal views, and adapt into a single-column mobile layout exposing all Herdr-panel tabs (Tasks with queue controls, Projects with limits/services/sprints, Costs, and dialogs).

#### Scenario: Mini App auto-authenticates and adapts to mobile viewport
- **WHEN** an operator opens the embedded Web UI inside Telegram Mini App on a narrow screen
- **THEN** the client calls `WebApp.ready()` and `WebApp.expand()`, exchanges `initData` for a session token, hides the manual Bearer token bar, renders single-column list-to-detail navigation with a back button, and remains fully usable in a regular desktop browser with manual Bearer token login

## MODIFIED Requirements

### Requirement: Per-task dialog for additional information, requeue, and read-only AI Q&A
The Control API SHALL expose `GET /api/v1/tasks/{project_id}/{task_key}/messages` (`read` scope) and `POST /api/v1/tasks/{project_id}/{task_key}/messages` (`control` scope, `Idempotency-Key`) supporting modes `chat`, `note`, and `note_and_requeue` for both run-backed tasks and unrun queued board tasks (`board_queue_items`). All stored messages SHALL reject raw secrets and redact PII; persisted operator notes SHALL be injected into subsequent workflow executions for that task.

#### Scenario: Operator opens dialog and asks AI about an unrun queued task
- **WHEN** an operator opens `GET /api/v1/tasks/proj-a/TASK-99/messages` and posts `{"mode": "chat", "text": "What is this task about?"}` for a pending task present in `board_queue_items` with zero runs
- **THEN** both requests succeed with HTTP `200`, the AI prompt safely handles the absent `latest_run`, and messages are stored and returned without `404` or `500` errors

#### Scenario: Operator adds info and requeues a task
- **WHEN** a `control`-scoped operator posts `{"mode": "note_and_requeue", "text": "Repro steps with user@example.com"}` to `/api/v1/tasks/proj-a/TASK-1/messages`
- **THEN** the PII-redacted note is stored in the task dialog thread, posted as a comment to the tracker ticket, quarantine (if any) is released, the ticket is transitioned to `todo`, and the next workflow run receives the note in its task context

#### Scenario: Operator asks read-only AI about a specific task
- **WHEN** a `control`-scoped operator posts `{"mode": "chat", "text": "Why did the last attempt fail?"}` to `/api/v1/tasks/proj-a/TASK-1/messages` with a configured LLM router
- **THEN** the service queries the read-only LLM router grounded only in sanitized task metadata, stage events, diff excerpt, and thread history, records usage against the project budget, stores both messages, and returns the AI reply

#### Scenario: Secret-bearing dialog message is rejected
- **WHEN** a client submits a message containing a raw credential or API token to `/api/v1/tasks/proj-a/TASK-1/messages`
- **THEN** the API returns HTTP `400` and persists nothing to SQLite or the external tracker
