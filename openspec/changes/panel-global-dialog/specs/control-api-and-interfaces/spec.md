# Spec Delta

## ADDED Requirements

### Requirement: Panel-scoped dialog messaging API and read-only AI Q&A
The Control API SHALL expose `GET /api/v1/panel/messages` (`read` scope) and `POST /api/v1/panel/messages` (`control` scope, `Idempotency-Key`) for a dedicated panel-wide dialog thread isolated from project and task threads. `POST` SHALL support `chat` (read-only LLM Q&A grounded in global panel status, service health, projects, task counts/attention items, pending approvals, and panel thread history), `note`, and `intake`, rejecting raw secrets and redacting PII.

#### Scenario: Operator queries panel-wide AI chat and stores panel notes
- **WHEN** a `control`-scoped client posts `{"mode": "note", "text": "Review stuck tasks for user@example.com"}` and `{"mode": "chat", "text": "Which services or tasks need attention?"}` to `/api/v1/panel/messages`
- **THEN** the PII-redacted note and AI reply are stored in the panel thread without appearing in any project or task dialog thread, `GET /api/v1/panel/messages` returns them in chronological order, and `GET /api/v1/status` reflects the updated `panel_messages_count`

#### Scenario: Operator submits analyzer-routed intake from panel dialog
- **WHEN** a `control`-scoped client posts `{"mode": "intake", "text": "Fix timeout in worker poll loop", "create_ticket": true}` to `/api/v1/panel/messages`
- **THEN** the service routes the request through analyzer-first intake without requiring a pre-selected project, persists the operator message in the panel thread, and returns the intake action result

#### Scenario: Secret-bearing or unauthorized panel dialog request is rejected
- **WHEN** a `read`-scoped client posts to `/api/v1/panel/messages` or a `control`-scoped client submits a message containing a raw credential or API token
- **THEN** the API returns HTTP `403` for insufficient scope or HTTP `400` for secret rejection and persists nothing to SQLite or external trackers

### Requirement: Panel-scoped interactive dialog session registration and cost attribution
`POST /api/v1/dialog-sessions` (`control` scope) SHALL support registering panel-scoped sessions (`scope: "panel"`) without a project profile, returning the Autofixer root as `workspace_root`. Metered panel dialog spend SHALL count toward global daily budgets and appear under an explicit panel-dialog bucket in `GET /api/v1/costs` without inflating any project's spend or task counts.

#### Scenario: Panel interactive session registers and attributes spend separately from projects
- **WHEN** a `control`-scoped client registers a dialog session with `{"scope": "panel", "agent_key": "claude"}` and incremental usage sync records tokens and cost
- **THEN** registration succeeds with HTTP `200` and `workspace_root` set to the Autofixer root, `GET /api/v1/costs` includes the spend in global totals, `by_model`, `by_day`, and an explicit panel-dialog entry in `by_task` without altering any project's daily usage or `tasks_count`

#### Scenario: Read-only token cannot register a panel dialog session
- **WHEN** a `read`-scoped client sends `POST /api/v1/dialog-sessions` with `{"scope": "panel", "agent_key": "claude"}`
- **THEN** the API returns HTTP `403` and creates no session record

### Requirement: Global panel dialog launcher and full-panel inline dialogs in Herdr and Web UI
Both the Herdr desktop mod and the built-in Web UI (including Telegram Mini App) SHALL provide a persistent top-bar `Диалог` button accessible from every tab and detail view, and SHALL open all dialogs (panel, task, and project) inline across the full panel area with a `← Назад` return control rather than in a separate floating window or popup modal.

#### Scenario: Operator opens global panel dialog inline in Herdr desktop mod
- **WHEN** an operator clicks `Диалог` in the pinned Herdr panel header while the panel is hosted in a personal layout
- **THEN** the mod replaces the Autofixer panel block in-place with a full-panel dialog view (compact header with `← Назад`, agent switcher, and `Заметки / Идеи` toggle above the live terminal or notes pane), starts panel agents with `--cwd` set to the Autofixer root and empty project/task env vars seeded with sanitized panel-wide context, and clicking `← Назад` restores the Autofixer panel and prior tab/selection while keeping the agent running in the background

#### Scenario: Operator opens task or project dialog inline in Herdr without a floating window
- **WHEN** an operator clicks `Диалог` inside a task card or project card in the Herdr panel
- **THEN** the dialog opens inline across the full Autofixer panel slot with that task's or project's workspace and context instead of spawning a separate floating window, falling back to an overlay only when the panel is not inside a mutable personal layout tree

#### Scenario: Operator opens panel, task, or project dialog inline in Web UI or Telegram Mini App
- **WHEN** an operator clicks `Диалог` in the top bar, a task card, or a project card in the Web UI or Telegram Mini App
- **THEN** the UI renders the dialog full-height and full-width inside the panel shell (pinned `← Назад` header, scrollable thread, pinned composer with `Спросить AI`, `Заметка`, scope-specific actions, and `Копировать для агента`), wires Telegram `BackButton` to exit the dialog, and returns to the exact prior tab and detail view on back
