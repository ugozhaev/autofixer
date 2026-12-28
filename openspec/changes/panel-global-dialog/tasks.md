# Tasks

## 1. Echelon 1 — Panel Dialog Backend, Session Metering & Cost Attribution

- [x] 1.1 Update `autofixer/observability/store.py` (`get_cost_analytics`) to bucket `"__panel__"` dialog usage (`dialog_sessions` and `panel-chat`) under `"(panel dialog)"` without counting it toward `tasks_count`; verify via unit test in `tests/control/test_control_api.py`.
- [x] 1.2 Add `PANEL_DIALOG_PROJECT_ID = "__panel__"` and implement `list_panel_messages`, `post_panel_message` (modes `chat`, `note`, `intake` with secret rejection, PII redaction, idempotency, and panel-wide sanitized LLM prompt), `panel_messages_count` in `get_status`, global daily budget fallback in `_run_dialog_chat`, and `scope="panel"` support in `register_dialog_session` (returning `autofixer_root` as `workspace_root`) in `autofixer/control/service.py`; verify via Control API tests in Docker.
- [x] 1.3 Expose `GET /api/v1/panel/messages` (`read`), `POST /api/v1/panel/messages` (`control`, `Idempotency-Key`), and `scope` forwarding on `POST /api/v1/dialog-sessions` plus OpenAPI 3.1 paths in `autofixer/control/http.py`; add HTTP & service tests in `tests/control/test_control_api.py` covering `chat`, `note`, `intake`, scope enforcement (`403`), secret rejection (`400`), panel session registration/sync, and cost attribution, and run `docker compose -f docker/test.compose.yaml run --rm -T --no-deps autofixer-checks python3 -B -m unittest tests/control/test_control_api.py -v`.

## 2. Echelon 2 — Web UI / Telegram Mini App Global Launcher & Full-Panel Inline Dialogs

- [x] 2.1 Add persistent `#panelDialogBtn` (`Диалог`) to `.topbar-actions` and `#dialogPane` full-panel dialog container inside `.app-shell` in `autofixer/control/web/index.html` and style `body.dialog-open` full-panel dialog layout in `autofixer/control/web/style.css`; verify HTML/CSS structure and responsive full-height layout.
- [x] 2.2 Update `autofixer/control/web/app.js` to add `openPanelDialog`, render all dialog scopes (`panel`, `task`, `project`) inline inside `#dialogPane` with pinned `← Назад` header, full-height scrollable thread, pinned composer/actions, `Копировать для агента` (including panel-wide context), Telegram `BackButton` integration, `status.panel_messages_count` badge sync, and `"__panel__"` -> `"Панель"` label in Costs tab while keeping Limits in `.modal-backdrop`; update `tests/control/test_web_and_mcp.py` to assert `#panelDialogBtn`, `#dialogPane`, `.dialog-pane`, and `/api/v1/panel/messages`, and verify with `node --check autofixer/control/web/app.js` and `tests/control/test_web_and_mcp.py` in Docker.

## 3. Echelon 3 — Herdr Desktop Mod Global Launcher, Full-Panel Inline Dialogs & Verification

- [x] 3.1 Add persistent `Диалог` button in `renderHeader`, full `scopeType === "panel"` context/session support (`openPanelDialogModal`, `dialogScopeKey`, `fetchDialogContext`, `buildAgentPrompt` with panel-wide context, `spawnDialogTerminal` with `scope: "panel"`, `cwd: autofixer_root`, and empty project/task env vars), and in-place full-panel layout replacement (`layout.set` swapping the `autofixer-panel` node with `af-panel-inline-dialog` and restoring it + prior `shared` view state on `← Назад`, with compact narrow-ready `renderTermHeader` and `openOverlay` fallback for non-personal layouts) for all dialog scopes (`panel`, `task`, `project`), plus `"__panel__"` -> `"Панель"` label in Costs tab in `clients/herdr-mod/main.js`; sync to `~/.config/herdr-app/mods/autofixer-panel/main.js` and verify with `node --check clients/herdr-mod/main.js` and `herdr-app check ~/.config/herdr-app/mods/autofixer-panel`.
- [ ] 3.2 Run full integration checks (`bash check.sh all`, including `tests/test_repo_hygiene.py`), restart `autofixer-control.service`, verify `/api/v1/panel/messages` and `/` live, inspect Herdr live status (`herdr-app status`), and update `STATE.md` (<= 100 lines).

## Workflow follow-up

- Archive the completed change via `openspec archive panel-global-dialog --yes` once all tasks pass verification.
