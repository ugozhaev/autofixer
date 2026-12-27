# Tasks

## 1. Echelon 1 — Hosting Providers PR Status & Explicit Merge

- [x] 1.1 Add `PRStatus`, `parse_pr_number`, `get_pr_status`, and `merge_pr` across `autofixer/vcs/hosting/base.py`, `bitbucket.py`, `forgejo.py`, and `github.py` (while keeping `open_draft_pr` strictly non-merging). Add unit tests in `tests/vcs/test_hosting_and_runners.py` verifying PR URL parsing, status checks, and merge API payloads for all three providers, and verify via Docker `bash check.sh unit`.

## 2. Echelon 2 — Service API, HTTP Endpoint, and Post-Merge Hooks

- [x] 2.1 Implement `ControlService.merge_run_prs(auth, run_id, *, confirm=False, idempotency_key=None)` in `autofixer/control/service.py` with `control` scope enforcement, live `git merge-tree` + provider preflight, sequential `merge_order` execution, conflict abort before any merge, status update to `merged`, audit event, and `merge_post_hook` invocation. Wire `POST /api/v1/runs/{run_id}/merge` and OpenAPI spec in `autofixer/control/http.py` and wire `hosting_factory` + `merge_post_hook` (tracker comment + unblock waiting dependencies) in `autofixer/cli.py`. Add unit tests in `tests/control/test_control_api.py` covering `read` 403, preflight (`confirm=false`), conflict abort, confirmed merge chain, and idempotency, and verify via Docker `bash check.sh unit`.

## 3. Echelon 3 — Two-Step Confirmation in Web UI, Herdr Mod, and Telegram

- [x] 3.1 Add two-step `Merge PRs` -> preflight -> `Confirm Merge` / `Cancel` controls to Web UI (`autofixer/control/web/app.js`, `style.css`) and Herdr panel (`clients/herdr-mod/main.js`, synced to `~/.config/herdr-app/mods/autofixer-panel/main.js` and validated with `herdr-app check`).
- [x] 3.2 Add two-step Telegram inline buttons (`merge_ask:<run_id>` -> `merge_confirm:<run_id>` / `merge_cancel:<run_id>`) in `autofixer/messengers/base.py`, `autofixer/messengers/telegram.py`, and `autofixer/workflows/supervisor.py`. Add unit tests in `tests/messengers/test_telegram_gateway.py` covering two-step merge confirmation and cancellation, and verify via Docker `bash check.sh unit`.

## 4. Echelon 4 — Full Verification

- [x] 4.1 Run `mypy --ignore-missing-imports autofixer`, `herdr-app check`, and full Docker verification (`bash check.sh all`, including `test_repo_hygiene.py`), confirming 0 errors and all tests green.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive operator-confirmed-pr-merge --yes` once all tasks and `bash check.sh all` pass.
