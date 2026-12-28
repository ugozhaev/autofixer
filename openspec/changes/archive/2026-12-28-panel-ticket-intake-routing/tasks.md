# Tasks

## 1. Echelon 1 — Intent/Project Classifier, Storage Helpers & Core Auto-Routing

- [x] 1.1 Add `update_idea_ticket(idea_id, *, project_id, ticket_key)` and single-row `upsert_board_queue_item(...)` in `autofixer/observability/store.py`, and verify with SQLite unit tests in `tests/core/test_lease_and_budgets.py`.
- [x] 1.2 Enrich `TaskClassifier` (`autofixer/triage/classifier.py`) with sanitized per-project metadata (`id`, `mode`, `board_id`, `labels`, repo aliases + brief sanitized README snippet) and add `classify_intake(...)` returning `intent` (`ticket` | `idea` | `ambiguous`), `project_id`, `work_type`, `complexity`, `confidence`, and `rationale`; verify ticket, idea, and ambiguous classification in `tests/triage/` via Docker `unittest`.
- [x] 1.3 Upgrade `make_intake_handler` (`autofixer/cli.py`), `ControlService.submit_intake`, and `ControlService.decide_approval` (`autofixer/control/service.py`) to reject raw secrets up front, support `dry_run=True` preview and `auto_intent=True` (`ticket_created` vs `saved_idea` vs `needs_clarification`), create `intake_routing` pending approvals on ambiguity, materialize tickets on approval with optional `project_id` override (or keep as idea on reject), and upsert newly created tickets into `board_queue_items`; verify in `tests/control/test_control_api.py`.

## 2. Echelon 2 — HTTP Control API, OpenAPI, and Analyzer-First Telegram Bot

- [x] 2.1 Extend `POST /api/v1/intake` (`auto_intent`, `dry_run`, `task_type`, `labels`) and `POST /api/v1/approvals/{id}/approve` (optional `project_id` override) plus OpenAPI 3.1 schema in `autofixer/control/http.py`; verify scopes (`403` for `read`), idempotency, dry-run, auto-routing (`ticket_created` / `saved_idea` / `needs_clarification`), and override approval in `tests/control/test_control_api.py`.
- [x] 2.2 Update `MessengerGateway` (`autofixer/messengers/base.py`) so authorized private plain-text messages, `/task <текст>`, and project-less `/intake` run through analyzer-first routing, present compact inline buttons (`rt:<approval_id>:<idx>` for projects + `reject:<approval_id>` for «Сохранить как идею», within Telegram's 64-byte limit) when unclear, update `/help`, and always send a clear Russian report of the completed action; verify in `tests/messengers/test_messengers.py`.

## 3. Echelon 3 — Web UI + Telegram Mini App, Herdr Mod, and End-to-End Verification

- [x] 3.1 Upgrade the shared Web UI / Telegram Mini App (`autofixer/control/web/index.html`, `app.js`, `style.css`) `+ Идея` drawer into analyzer-first `+ Тикет` (default `Авто: тикет или идея`, «Отправить (авто)», «Анализ», «Только идея», inline disambiguation buttons for project vs idea, clear post-action report with clickable ticket link, `tgWebApp.BackButton` integration, and mobile Mini App styling); verify `node --check` and tests in `tests/control/test_web_and_mcp.py`.
- [x] 3.2 Add `+ Тикет` action and inline analyzer-first ticket/idea creation, disambiguation, and action reporting to `clients/herdr-mod/main.js`, mirror to `~/.config/herdr-app/mods/autofixer-panel/main.js`, and verify with `node --check` and `herdr-app check /home/user/.config/herdr-app/mods/autofixer-panel`.
- [x] 3.3 Run full Docker verification (`bash check.sh all`), restart `autofixer-control.service` and `autofixer-telegram.service`, smoke-test `POST /api/v1/intake` dry-run against the live Control API, and update `STATE.md`.

## Workflow follow-up

- Archive the completed change via `openspec archive panel-ticket-intake-routing --yes` after all tasks and Docker verification pass.
