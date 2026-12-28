# Proposal

## Why

Operators currently have two pain points with dialogs in the Autofixer panel:
1. Dialogs can only be opened from inside a specific task card or project card (always binding workspace `cwd` and prompt context to that single project or task), leaving no single global entry point grounded in the **panel's own context** (overall status, service health, all projects, queue/problem overview, and the Autofixer workspace).
2. Opening a dialog spawns a separate floating window in Herdr (`openOverlay kind: "window"`) or a floating modal popup in Web UI (`.modal-backdrop`), instead of opening inline across the full Autofixer panel.

## What Changes

- **Panel-level dialog Control API (`GET /api/v1/panel/messages`, `POST /api/v1/panel/messages`):**
  - Add a dedicated panel-scoped dialog thread stored in `dialog_messages` under reserved scope `project_id = "__panel__"`, `task_key = ""` (never colliding with or mixing into project/task threads).
  - Support `chat` (read-only AI Q&A grounded in global panel status, external service health, all projects summary, global task status counts, top active/attention/problem tasks, pending approvals, recent events, and panel dialog history), `note` (sanitized operator notes), and `intake` (unscoped analyzer-routed idea/ticket intake across projects).
  - Reject raw secrets and redact PII on ingress; enforce `read` scope on `GET` and `control` scope + `Idempotency-Key` on `POST`.
  - Expose `panel_messages_count` in `GET /api/v1/status` so clients can display a message counter on the top-bar button without extra polling.
- **Panel-level interactive dialog session metering (`POST /api/v1/dialog-sessions`):**
  - Allow registering interactive dialog sessions with `scope: "panel"` (or `project_id: "__panel__"`), resolving `workspace_root` to the Autofixer repository root (`autofixer_root`) without requiring a matching project profile.
  - Attribute panel dialog spend (both interactive CLI sessions and AI chat turns) to `"__panel__"` under global daily budget limits without polluting any individual project's daily budget or task totals, and group it explicitly under `"(panel dialog)"` in `GET /api/v1/costs`.
- **Single global `Диалог` launcher + full-panel inline dialogs in Herdr desktop mod and Web UI / Telegram Mini App:**
  - Add a persistent `Диалог` button in the pinned top header bar (next to `+ Тикет`) across both interfaces, accessible from any tab (`Задачи`, `Проекты`, `Расходы`) and any detail view.
  - Render **all dialogs** (`panel`, `task`, and `project`) **inline across 100% of the Autofixer panel** instead of opening separate floating windows or modal popups:
    - In **Herdr mod**: replace the `autofixer-panel` layout block in-place via `layout.set` with a full-panel column (`[compact header with ← Назад, agent switcher, Заметки, В таб ↗, ↻, Стоп; live terminal or notes body]`) preserving panel width/height, saving and restoring the panel's prior view state (tab, selected task/project, filters) on `← Назад` while keeping the agent running in the background. Fall back to `openOverlay` only when the mod is not hosted inside a mutable personal layout tree.
    - In **Web UI / Telegram Mini App**: render all dialogs as a full-panel view filling `.app-shell` (pinned header with `← Назад`, scrollable message thread, pinned composer & actions footer) without `.modal-backdrop` popup chrome, integrated with Telegram `BackButton`, and preserving the active tab and detail view on exit; label `"__panel__"` cleanly as `Панель` in the Costs tab.

## Out of Scope / Deferred

- Telegram bot chat command for panel dialog threads (messenger remains focused on status, approvals, and intake).
- Executing arbitrary mutating panel actions directly from the read-only `chat` LLM mode (mutating actions remain explicit operator clicks or interactive agent tool calls via scoped API/CLI).
- Persisting UI-local transient filter selections (such as an uncommitted search draft) inside SQLite panel dialog context.
- Converting the compact project-limits form modal into an inline view (stays a compact form dialog).

## Capabilities

### New Capabilities
- *(none — extends existing Control API, dialog session metering, and UI interface capability)*

### Modified Capabilities
- `control-api-and-interfaces`: Add panel-scoped dialog messaging API, panel-scoped interactive dialog session registration and cost attribution, global top-bar `Диалог` launcher, and full-panel inline dialog presentation across Herdr mod and Web UI / Telegram Mini App.

## Impact

- **Backend / Storage:**
  - `autofixer/observability/store.py` (label panel dialog spend as `"(panel dialog)"` in `get_cost_analytics` and exclude from task counts)
  - `autofixer/control/service.py` (`PANEL_DIALOG_PROJECT_ID`, `list_panel_messages`, `post_panel_message`, `register_dialog_session` panel scope, `_run_dialog_chat` global budget cap fallback, `get_status` `panel_messages_count`)
  - `autofixer/control/http.py` (`/api/v1/panel/messages` GET/POST, `POST /api/v1/dialog-sessions` `scope` parameter, OpenAPI 3.1 spec entries)
- **Clients:**
  - `clients/herdr-mod/main.js` (top-bar `Диалог` button, `scopeType === "panel"`, in-place full-panel layout swap via `layout.set` + state save/restore for `panel`/`task`/`project` dialogs with overlay fallback, compact header for narrow panel width, Costs label)
  - `autofixer/control/web/index.html`, `autofixer/control/web/style.css` & `autofixer/control/web/app.js` (top-bar `Диалог` button, `openPanelDialog`, full-panel inline dialog view inside `.app-shell` for `panel`/`task`/`project` dialogs, panel agent-context copy, Costs label)
- **Tests:**
  - `tests/control/test_control_api.py` and `tests/control/test_web_and_mcp.py`
