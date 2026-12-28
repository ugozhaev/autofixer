# Tasks: Per-Task Queue Priority Reordering and Execution Hold

## 1. Echelon 1 — Storage & Worker Queue Ordering

- [x] 1.1 Add `task_queue_controls` and `board_queue_items` tables and CRUD helpers (`get_queue_controls_for_board`, `upsert_task_queue_control`, `replace_board_queue_items`, `list_board_queue_items`) in `autofixer/observability/store.py` plus `order_tasks_with_queue_controls` in `autofixer/core/budgets.py`; verify priority ordering, zero-token hold exclusion, and secret/PII checks in `tests/core/test_lease_and_budgets.py`.
- [x] 1.2 Wire `replace_board_queue_items` and `order_tasks_with_queue_controls` into `_run_poll_cycle` in `autofixer/cli.py` so held tasks are skipped before classification/claiming and boosted tasks are selected first; verify poll ordering and hold skipping with unit tests.

## 2. Echelon 2 — Control API & MCP Queue Controls

- [x] 2.1 Merge `board_queue_items` and `task_queue_controls` into `ControlService.list_tasks`, `get_task_detail`, and `resolve_effective_task_state` (including unrun pending tasks with `attempts_count: 0`, `queue_position`, `queue_priority`, `held`, `hold_reason`), add `set_task_queue` supporting `top`/`up`/`down`/`bottom`/`reset`/`hold`/`unhold` and explicit priority/held, expose `POST /api/v1/tasks/{project_id}/{task_key}/queue` in `autofixer/control/http.py` and `autofixer_set_task_queue` in `autofixer/control/mcp.py`; verify all actions, scopes, secret rejection, and unrun task detail in `tests/control/test_control_api.py` and `tests/control/test_web_and_mcp.py`.

## 3. Echelon 3 — Herdr Mod & Web UI Queue Controls + Verification

- [x] 3.1 Update `clients/herdr-mod/main.js` (and sync to `/home/user/.config/herdr-app/mods/autofixer-panel/main.js`) to display `#N` queue position and `не брать` badges on task cards/details and add queue reorder (`⤒`, `↑`, `↓`, `⤓`, `Сброс`) and hold/unhold (`Не брать` / `Вернуть в очередь`) buttons with tooltips; verify with `herdr-app check` and `herdr-app status`.
- [x] 3.2 Update `autofixer/control/web/app.js` to display queue position / hold badges and add reorder and hold/unhold controls in task cards and task detail; verify with `node --check autofixer/control/web/app.js`.
- [x] 3.3 Run full verification (`bash check.sh all`, `mypy`, `herdr-app check`, live `autofixer-control` restart + `/api/v1/tasks?status_group=queued` smoke test) and confirm zero repo hygiene leaks.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive task-queue-priority-and-hold --yes` after verification passes and update `STATE.md`.
