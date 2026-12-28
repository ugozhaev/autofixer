# Tasks

## 1. Echelon 1 — Storage Schema and Aggregated Control API

- [x] 1.1 Add additive `task_title` and `ticket_url` columns + `(project_id, task_key, updated_at)` index to SQLite `runs` in `autofixer/observability/store.py` (with PII redaction and `http(s)`-only URL normalization), plus task-aggregation and latest-board-poll query helpers; update `autofixer/workflows/engine.py` to persist `task_title`/`ticket_url` strictly after `contains_secrets` checks pass, and verify via unit tests in `tests/observability/` and `tests/control/` inside Docker (`bash check.sh test`).
- [x] 1.2 Implement `ControlService.list_tasks`, `ControlService.get_task_detail`, enriched `list_projects` + `get_project_detail` (per-project daily budget usage, `active_runs`, `last_poll`), and HTTP/OpenAPI routes (`GET /api/v1/tasks`, `GET /api/v1/tasks/{project_id}/{task_key}`, `GET /api/v1/projects/{project_id}`, `GET /api/v1/sprints`, `POST /api/v1/sprints/refill`) in `autofixer/control/service.py` and `autofixer/control/http.py`; verify contract tests (grouping, `status_counts`, filtering, sorting, 404s, scope enforcement, idempotency, OpenAPI) pass in Docker (`bash check.sh all`).

## 2. Echelon 2 — Herdr Desktop Panel (Two-Tab Tasks Feed & Projects)

- [x] 2.1 Rebuild `clients/herdr-mod/main.js` with the fixed global header (`ACTIVE`/`PAUSED`, global daily spend/limit, active slots, `Refresh`, `Poll`, `Pause`/`Resume`), two strictly separated tabs (`Задачи` | `Проекты`), clickable top status-summary counters, project filter chips, sort controls (`Внимание`, `Свежие`, `Стоимость`, `Попытки`), grouped task feed cards, and inline click-through task detail screen (`← Назад`, Approve/Reject, clickable/copyable PR links, two-step Merge PRs, quarantine release, stage timeline, attempt switcher, scrollable Diff view).
- [x] 2.2 Implement the project-only `Проекты` tab and inline click-through project detail view in `clients/herdr-mod/main.js` (per-project active/paused state and quick Pause/Resume, daily budget spend vs limits, repository list with `base` and `delivery`, active sprint status + `Refill`, and last `board_poll` timestamp/queue); sync to `~/.config/herdr-app/mods/autofixer-panel/main.js` and verify with `herdr-app check ~/.config/herdr-app/mods/autofixer-panel`, `herdr-app status` (`errors: []`), and visual inspection via `herdr-app shot`.

## 3. Echelon 3 — Built-in Web UI & Full Verification

- [x] 3.1 Rebuild `autofixer/control/web/{index.html,app.js,style.css}` with the matching two-tab (`Задачи` | `Проекты`) responsive master-detail layout: top status-summary chips, project/type/search filters and sorting in `Задачи`, sticky task detail pane (`Обзор` / `Таймлайн` / `Diff`, contextual actions, two-step Merge PRs, attempt history), project-only `Проекты` tab with detail inspector (budgets, repos, sprint status + Refill, last poll), collapsible Quick Intake drawer, and live SSE refresh preserving selection; extend `tests/control/test_web_and_mcp.py` to assert the served HTML/JS/CSS assets and API integration.
- [x] 3.2 Run full verification (`bash check.sh all` in Docker, `herdr-app check` + live `herdr-app shot` after restarting `autofixer-control` if active) and update `STATE.md` (<= 100 lines).

## Workflow follow-up

- Archive the completed change via `openspec archive task-feed-and-project-tabs-ui --yes` once all tasks are checked and `bash check.sh all` is green.
