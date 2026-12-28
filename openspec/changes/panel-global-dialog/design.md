# Design

## Context

See [proposal.md](proposal.md) for motivation. Currently, interactive dialogs in Autofixer support only `task` and `project` scopes, and both clients render dialogs in separate floating containers:
- Herdr mod (`clients/herdr-mod/main.js`) calls `openOverlay({ kind: "window", width: 860, height: 620, ... })`.
- Web UI (`autofixer/control/web/`) renders dialogs inside `.modal-backdrop` -> `.modal-box`.

Inspection of the active Herdr desktop layout (`~/.config/herdr-app/layouts/multi-space.json`) and `~/.config/herdr-app/mods/multi-side/pinned.js` confirms that `autofixer-panel` is mounted as a top-level layout block inside a personal layout tree, and personal layouts support live structural updates via `run("layout.set", { layout })` (including embedding live `{ terminal: "<address>" }` blocks directly in the layout tree).

## Goals / Non-Goals

**Goals:**
- Introduce a first-class `"panel"` dialog scope with zero SQLite schema migrations.
- Keep panel messages, interactive terminal sessions, and spend strictly isolated from individual project/task threads and project daily budgets.
- Open **all** dialogs (`panel`, `task`, `project`) inline occupying 100% of the Autofixer panel in both Herdr desktop mod and Web UI / Telegram Mini App, with a clean `← Назад` return to the exact prior panel view.
- Preserve all security invariants (strict bearer scope checks, secret rejection, PII redaction, no filesystem path leakage to `read`-scoped endpoints).

**Non-Goals:**
- Changing SQLite table schemas or migrating historical rows.
- Adding a Telegram bot command for panel dialogs.
- Allowing read-only `chat` LLM replies to mutate state directly.
- Converting the compact project-limits form overlay/modal into an inline full-panel screen.

## Decisions

### 1. Reserved storage scope key: `PANEL_DIALOG_PROJECT_ID = "__panel__"`
- **Decision:** Store panel dialog rows in `dialog_messages`, `dialog_sessions`, and `budget_usage` with `project_id = "__panel__"` and `task_key = ""`.
- **Rationale:**
  - Zero DDL migration; all existing SQLite indexes work unchanged.
  - Non-empty sentinel avoids falsy checks (`if project_id:`) in `StateStore` where `""` or `None` means "unfiltered / all projects".
  - Global daily usage (`get_daily_usage(day)`) includes `"__panel__"`, while per-project daily usage excludes it.
  - `count_dialog_messages()` isolates `{("__panel__", ""): N}` from all project and task counts.
- **Alternative considered:** Empty string `project_id = ""` or dedicated tables — rejected due to filter ambiguity and schema/query duplication.

### 2. Dedicated HTTP endpoints & session scope
- **Decision:**
  - `GET /api/v1/panel/messages` (`read` scope, `?limit=100`) -> `{"messages": [...]}`
  - `POST /api/v1/panel/messages` (`control` scope, `Idempotency-Key`) -> `{"ok": True, "message": ..., "reply": ..., "intake": ..., "messages": [...]}`
  - Extend `GET /api/v1/status` with `panel_messages_count: int` (without exposing `autofixer_root` to `read` scope).
  - Extend `POST /api/v1/dialog-sessions` to accept `scope: "panel"` (or `project_id: "__panel__"`), resolving `workspace_root = autofixer_root` without requiring a matching project profile.
- **Rationale:** Keeps project-scoped routes strictly validated against `self.profiles` and documents panel endpoints cleanly in OpenAPI 3.1.

### 3. Full-panel inline dialog in Herdr via in-place `layout.set` replacement
- **Decision:** When opening or switching any dialog (`panel`, `task`, or `project`) in `clients/herdr-mod/main.js`:
  1. Locate the `autofixer-panel` node (or an already-open `af-panel-inline-dialog` wrapper node) in `layout()`.
  2. When found in a personal layout (i.e., `layout()` is non-null and not a shipped read-only layout name such as `main`, `terminals`, `win98`):
     - Persist the panel's original block identity (`origId`, `origProps`, `min`, `max`) in `shared("autofixer.inline_panel_orig")` (only on initial entry from the panel, never overwriting while switching agents/modes inside an open inline dialog) and persist the panel's navigation state (`activeTab`, `selectedTaskRef`, `selectedProjectId`, `filterProject`, `filterStatusGroup`, `filterSort`, `includeArchived`) in `shared("autofixer.view_state")` so returning via `← Назад` restores the exact screen.
     - Replace the block in-place via `run("layout.set", { layout: next })` with a `column` node (`id: "af-panel-inline-dialog"`) inheriting the node's live `size` (preserving the user's current dragged panel width!), `min`, `max`, `divider: { width: 1, color: "border" }`, `resizable: false`, and two children:
       - `id: "af-panel-dlg-head"` (`size: { px: 96 }`): `{ mod: "autofixer-panel", props: { dialog: "term-header", inline: true, ... } }` — compact 2-3 row header with `← Назад`, scope label, spend badge, `В таб ↗`, `↻`, `Стоп`, agent chips, and `Заметки` toggle, sized so wrapped chips never clip at 320px width.
       - `id: "af-panel-dlg-body"`: `{ terminal: address }` (live interactive terminal right inside the panel) or `{ mod: "autofixer-panel", props: { dialog: "notes", inline: true, ... } }`.
     - Focus the embedded terminal via `run("pane.focus", { terminal })` when in terminal mode.
     - On `← Назад` (or `Стоп` / `В таб ↗`), sync/close session as appropriate and restore the original `{ id: origId, type: "block", content: { mod: "autofixer-panel", props: origProps }, size: currentInlineNode.size, ... }` via `layout.set`, clearing `autofixer.inline_panel_orig`.
  3. **Fallback:** If `autofixer-panel` is not present as a node in a mutable personal layout (e.g., opened via `pane.split --mod autofixer-panel` in a shipped layout), fall back to `openOverlay({ kind: "window", ... })` so other setups keep working without errors.
- **Alternative considered:** Rendering only `notes` inline and launching terminals in a split pane beside the panel — rejected because the user explicitly wants the dialog itself to live directly inside and occupy the full Autofixer panel without spawning separate windows/panes.

### 4. Full-panel inline dialog in Web UI / Telegram Mini App
- **Decision:** Keep `.modal-backdrop` exclusively for the compact Limits form modal (`type === "limits"`), and add a dedicated full-panel dialog layer `#dialogPane` inside `.app-shell` (activated by `body.dialog-open`):
  - When `body.dialog-open` is active, hide `.topbar`, `.intake-drawer`, `.tasks-filter-header`, and `.scroll-pane`, and show `#dialogPane` (`flex: 1; min-height: 0; display: flex; flex-direction: column; width: 100%; height: 100%;`) filling 100% of `.app-shell`.
  - `#dialogPane` structure:
    - Pinned top bar (`← Назад`, dialog title/scope, subtitle)
    - Optional error/notice banners
    - Scrollable full-height `.dialog-thread` (`flex: 1; min-height: 0; overflow-y: auto`)
    - Pinned bottom composer (`textarea` + action buttons: `Копировать для агента`, `Спросить AI`, and scope-specific buttons) with `env(safe-area-inset-bottom)` padding for mobile / Telegram Mini App.
  - Wire `handleMobileBack` and `tg.BackButton` so Back closes an open inline dialog first, returning immediately to the exact preserved tab and detail view (`state.activeTab`, `state.selectedTask`, `state.selectedProjectId` remain untouched).

### 5. Panel context assembly & Cost attribution
- **Backend `post_panel_message(..., mode="chat")`:** Ground the read-only LLM prompt in global status/budgets, service health summary, condensed projects list (up to 20), global `status_counts` + top active/attention/problem tasks (up to 12), pending approvals (up to 10), recent journal events (up to 10), and last 10 panel messages. Enforce `self.budgets.global_limits` in `_run_dialog_chat` when `project_id == PANEL_DIALOG_PROJECT_ID`, using `run_id = "panel-chat"`.
- **Backend `post_panel_message(..., mode="intake")`:** Delegate to `self.submit_intake(auth, source="panel-dialog", text=clean_text, project_id="", create_ticket=create_ticket, auto_intent=True)`.
- **Herdr `scopeType === "panel"`:** `dialogScopeKey("panel") -> "panel"`, fetches `/api/v1/status`, `/api/v1/projects`, `/api/v1/tasks?limit=15&sort=attention`, `/api/v1/approvals`, `/api/v1/panel/messages`; launches agent with `--cwd <autofixer_root>`, `AUTOFIXER_PROJECT_ID=""`, `AUTOFIXER_TASK_KEY=""`, and panel-wide initial prompt (plus `dialog-tracker ... --project <id>` hint).
- **Cost analytics:** In `StateStore.get_cost_analytics`, classify `pid == "__panel__"` dialog rows (`is_dlg` or `run_id == "panel-chat"`) as `task_key = "(panel dialog)"` excluded from `tasks_count`. Format `"__panel__"` as `"Панель"` in both UIs' Costs tab.

## Module & File Layout

- `autofixer/observability/store.py`: `get_cost_analytics` panel dialog bucketing.
- `autofixer/control/service.py`: `PANEL_DIALOG_PROJECT_ID`, `get_status` (`panel_messages_count`), `_run_dialog_chat` global cap fallback, `list_panel_messages`, `post_panel_message`, `register_dialog_session` (`scope="panel"`).
- `autofixer/control/http.py`: OpenAPI & handlers for `/api/v1/panel/messages` and `scope` on `/api/v1/dialog-sessions`.
- `clients/herdr-mod/main.js`: global `Диалог` button in `renderHeader`, `scopeType === "panel"`, in-place `layout.set` inline dialog lifecycle (`openDialogInline` / `closeInlineDialog` + `shared` state persistence) for all dialog scopes, compact narrow-ready `renderTermHeader`, overlay fallback, Costs label.
- `autofixer/control/web/index.html`, `style.css`, `app.js`: `#panelDialogBtn`, `#dialogPane` full-panel layout (`body.dialog-open`), `openPanelDialog`, inline rendering for `panel`/`task`/`project` dialogs, Telegram `BackButton` integration, Costs label.
- `tests/control/test_control_api.py` & `tests/control/test_web_and_mcp.py`: backend and Web UI coverage.

## Risks / Trade-offs

- **Risk:** Herdr restarts or hot-reloads while `af-panel-inline-dialog` is mounted in the layout, potentially stranding the user without the panel block.
  - **Mitigation:** Persist `autofixer.inline_panel_orig` in `shared` (written to `shared.json`), and always render `← Назад` in `term-header` with a safe default restore block `{ id: "autofixer-panel", type: "block", content: { mod: "autofixer-panel" }, size: currentSize }` if `orig` metadata is missing.
- **Risk:** Narrow panel (~320px) causes `term-header` chips to wrap and clip vertically.
  - **Mitigation:** Allocate `px: 96` for inline `af-panel-dlg-head`, use concise labels (`← Назад`, `↗`, `↻`, `Стоп`, `Заметки`), and let agent chips wrap cleanly inside `h_flex().flex_wrap()`.
- **Risk:** Panel AI chat prompt size with many projects/tasks.
  - **Mitigation:** Hard-cap item counts and redact all text fields before prompt construction.
- **Risk:** A future profile named `"__panel__"`.
  - **Mitigation:** Treat `PANEL_DIALOG_PROJECT_ID` as reserved in `ControlService`.

## Migration Plan

- No SQLite schema migration required.
- After Docker tests (`bash check.sh all`) and `herdr-app check` pass, sync `clients/herdr-mod/main.js` to `~/.config/herdr-app/mods/autofixer-panel/main.js` and restart `autofixer-control.service`.
- Rollback is a clean `git revert` (if Herdr had an inline dialog open during rollback, clicking `← Назад` restores the panel block).
