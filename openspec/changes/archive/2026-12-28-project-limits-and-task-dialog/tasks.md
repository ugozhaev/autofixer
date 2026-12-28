# Tasks

## 1. Echelon 1 — Storage, Runtime Limits, Board Sync, Cost Ledger, and Control API

- [x] 1.1 Extend `autofixer/core/budgets.py` with validated SQLite-backed per-project limit overrides (`get_project_limit_overrides`, `set_project_limit_overrides`, `reset_project_limit_overrides`, `effective_policy`, `effective_concurrency`) applied dynamically in `check_allowed` and `acquire_slot` while preserving global hard ceilings, plus model/provider/tier/stage/input/output token parameters on `record_usage`; pass them from `ModelRouter.invoke` in `autofixer/llm/router.py` and verify via `tests/core/test_lease_and_budgets.py` in Docker (`bash check.sh test`).
- [x] 1.2 Extend `autofixer/observability/store.py` with additive `runs.board_status` / `runs.board_synced_at` columns, additive `budget_usage` attribution columns (`model`, `provider`, `tier`, `stage`, `input_tokens`, `output_tokens`), `get_cost_analytics` (by model, task, project, day), `list_tasks_for_board_sync` / `sync_task_board_state`, and `dialog_messages` table (`add_dialog_message`, `list_dialog_messages`, `count_dialog_messages`) with secret rejection and PII redaction; inject persisted operator task notes into `WorkflowEngine.execute` (`autofixer/workflows/engine.py`) and sync live board statuses in `_run_poll_cycle` (`autofixer/cli.py`).
- [x] 1.3 Implement `ControlService` methods (`update_project_limits`, `sync_task_status`, `resolve_effective_task_state` with live budget headroom + `board_status` + `queued` bucket, `list_task_messages`, `post_task_message`, `list_project_messages`, `post_project_message`, `get_cost_analytics`), wire `task_sync_handler`, `task_comment_handler`, and `optional_router` in `autofixer/cli.py`, expose all 7 HTTP/OpenAPI routes in `autofixer/control/http.py`, and verify backend contract tests in `tests/control/test_control_api.py` inside Docker (`bash check.sh all`).

## 2. Echelon 2 — Herdr Desktop Mod (Three Tabs, Modals, Board Status, Costs)

- [x] 2.1 Update `clients/herdr-mod/main.js` with three top tabs (`Задачи` | `Проекты` | `Расходы`), live `board_status` pills + `Синхр.` button on tasks, override indicator + `Лимиты` / `Диалог` buttons on projects, native Herdr modal overlays (`openOverlay` + `InputState`/`Input` initialized in `init()`) for `dialog: "limits"`, `dialog: "task"`, and `dialog: "project"`, and the **Расходы** tab (period selector, project filter, `Модели` / `Задачи` / `Проекты` breakdown with share bars).
- [x] 2.2 Sync `clients/herdr-mod/main.js` to `~/.config/herdr-app/mods/autofixer-panel/main.js` and verify with `herdr-app check ~/.config/herdr-app/mods/autofixer-panel`, `herdr-app status` (`errors: []`), and live screenshot inspection (`herdr-app shot`).

## 3. Echelon 3 — Web UI (Three Tabs, Modals, Costs) & End-to-End Verification

- [x] 3.1 Update `autofixer/control/web/{index.html,app.js,style.css}` with three tabs (`Задачи` | `Проекты` | `Расходы`), reusable modal dialogs for **Project Limits**, **Task Dialog** (`Спросить AI`, `Добавить инфо`, `Инфо + в работу`), and **Project Dialog** (`Спросить AI`, `Заметка`, `Создать идею/тикет`), live `board_status` pill + `Синхр.` button, and the **Расходы** analytics view (period/project filters, KPI summary, tables with share bars by model, task, project, and day); extend `tests/control/test_web_and_mcp.py` and verify via `node --check` and Docker `bash check.sh all`.
- [x] 3.2 Update local `autofixer-control.service` to pass `--models %h/.config/autofixer/models.toml`, reload/restart `autofixer-control`, run live smoke verification (limits, dialogs, board sync, `/api/v1/costs`, Herdr screenshot), and update `STATE.md` (<= 100 lines).

## Workflow follow-up

- Archive the completed change via `openspec archive project-limits-and-task-dialog --yes` once all tasks are checked and `bash check.sh all` is green.
