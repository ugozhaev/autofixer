# Proposal

## Why

Operators do not (and should not have to) memorize internal `project_id` values or manually decide up front whether a rough note should go straight to a project board or stay in the ideas inbox. Today, the Web UI / Telegram Mini App `+ Идея` drawer only saves raw inbox ideas (`create_ticket = false`), the Herdr desktop panel has no top-level intake form, and both `POST /api/v1/intake` and Telegram bot `/task` fail unless a `project_id` is manually typed. Every operator interface—Web UI, Telegram Mini App, Herdr panel, and Telegram bot—needs a unified analyzer-first intake flow that determines both **whether the input is an actionable ticket or an idea** and **which project it belongs to**, routes it automatically when clear, asks where to put it (specific project ticket vs idea inbox) when ambiguous, and always reports the action taken.

## What Changes

- **Analyzer-first intent & project routing on intake**:
  - Extend `TaskClassifier` with intake routing (`intent`: `ticket` | `idea` | `ambiguous`, plus `project_id`, `work_type`, `complexity`, `confidence`, `rationale`) using enriched sanitized project summaries (`id`, `mode`, `board_id`, `labels`, repo aliases, and optional brief sanitized README snippet).
  - Extend `ControlService.submit_intake` and `POST /api/v1/intake` to support `create_ticket=true` without a pre-selected `project_id` (`project_id=""`), `auto_intent=true` (default when `create_ticket=true` and `project_id=""`), `dry_run=true` (read-only analysis + draft preview), `task_type`, and `labels`.
  - When analyzing an unrouted request (`project_id=""`):
    - Reject raw secrets up front before any LLM/tracker call and redact PII.
    - If `intent == "ticket"` and `confidence >= 0.75` and `project_id` matches a configured project: formalize via `TicketFormalizer`, create the ticket on the matched project's board, record `project_id` and `ticket_key` on the `ideas` row, and immediately upsert the ticket into `board_queue_items`.
    - If `intent == "idea"` and `confidence >= 0.75`: save the redacted idea in the `ideas` inbox (with matched `project_id` if known) without creating a board ticket, and optionally return a promotable `intake_routing` approval / one-click promotion path so the operator can still turn it into a board ticket if desired.
    - If ambiguous (`intent == "ambiguous"`, `confidence < 0.75`, unmatched project, or unavailable classifier): save the idea and create a pending `intake_routing` approval with candidate projects and an inbox-only option so the operator decides in one click where to put it (project ticket vs keep as idea).
  - Extend `ControlService.decide_approval` and `POST /api/v1/approvals/{id}/approve` to accept an optional `project_id` override so approving `intake_routing` materializes the board ticket on the selected project and updates the idea record; rejecting (`decision = "rejected"`) keeps it as an idea in the inbox without creating a board ticket.
- **Web UI + Telegram Mini App (`autofixer/control/web/`) & Herdr desktop mod (`clients/herdr-mod/main.js`)**:
  - Upgrade `+ Идея` in the shared Web UI / Telegram Mini App header into `+ Тикет / Идея` (compact label `+ Запрос` or `+ Тикет`, with Telegram Mini App `BackButton` and mobile touch layout support) and add a matching button + inline intake view in the Herdr desktop mod.
  - Default to analyzer-first mode (`Авто: тикет или идея, проект по анализу`); operators only enter text and click **«Отправить»** (or **«Проанализировать»** for dry-run preview), with optional manual overrides (project selector, explicit «Сразу как идею» / «Сразу тикет»).
  - Always display a clear post-action report (created ticket + project + clickable link + rationale, saved as idea + rationale + «Создать тикет», or inline disambiguation buttons for project vs idea) and refresh the task feed.
- **Telegram Bot analyzer-first intake (`autofixer/messengers/base.py`)**:
  - Route plain-text messages in authorized private chats, `/task <текст>`, and project-less `/intake` through analyzer-first intake (with `/idea <текст>` still forcing inbox-only and `/task <known_project_id> <текст>` kept as an optional power-user shortcut).
  - When ambiguous, ask where to put it with inline buttons (`Тикет: <project>`, `Сохранить как идею`); when auto-saved as an idea, report clearly and include a one-click button to promote to a ticket if desired; always send a clear Russian report of the completed action.

## Capabilities

### New Capabilities

<!-- None: behavior extends existing board-ticket-intake and control-api-and-interfaces capabilities -->

### Modified Capabilities

- `board-ticket-intake`: Add analyzer-first intent (`ticket` vs `idea` vs `ambiguous`) and cross-project routing, read-only dry-run preview, ambiguous-routing approval creation (`intake_routing`), immediate `board_queue_items` sync on ticket creation, and secret rejection before LLM/tracker calls.
- `control-api-and-interfaces`: Extend `POST /api/v1/intake` and `POST /api/v1/approvals/{id}/approve` (optional `project_id` override), add analyzer-first ticket/idea creation & action reporting across Web UI, Telegram Mini App, and Herdr mod, and route Telegram private messages, `/task`, and `/intake` through the analyzer with inline project-vs-idea disambiguation buttons.

## Impact

- **Backend**: `autofixer/triage/classifier.py`, `autofixer/cli.py` (`make_intake_handler`), `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/observability/store.py`, `autofixer/messengers/base.py`.
- **UI Clients**: `autofixer/control/web/index.html`, `autofixer/control/web/app.js`, `autofixer/control/web/style.css` (shared by Web UI and Telegram Mini App), `clients/herdr-mod/main.js` (and synced operator copy).
- **Tests**: `tests/triage/`, `tests/control/test_control_api.py`, `tests/control/test_web_and_mcp.py`, `tests/messengers/`.
- **Out of scope / Deferred**: Splitting a single intake message into multiple tickets across several projects, external helpdesk sync, and binary attachment uploads during intake.
