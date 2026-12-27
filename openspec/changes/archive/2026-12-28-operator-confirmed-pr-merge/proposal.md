# Proposal: Operator-Confirmed PR Merge Chain

## Why

When a multi-repo task produces reviewed, verified PRs across multiple hosts (for example Bitbucket and Forgejo), operators currently have to open each PR separately, merge them manually in the right dependency order, and wait for periodic polling to notice the merge and unblock dependent tasks. Adding an explicit, two-step confirmed Merge action in the Control API, Web UI, Herdr panel, and Telegram preserves the strict **never auto-merge** invariant while letting the operator trigger the entire pre-checked merge chain and post-merge hooks (tracker update, run status `merged`, unblocking dependent tasks) from one place.

## What Changes

- **Hosting provider PR status & explicit merge (`multi-repo-vcs`):**
  - Add `get_pr_status(repo_cfg, pr_url)` and `merge_pr(repo_cfg, pr_url)` to `BitbucketHostingProvider`, `ForgejoHostingProvider`, and `GitHubHostingProvider`.
  - Automated workflows (`WorkflowEngine`, `SupervisorEngine`) MUST NEVER call `merge_pr`; merging is strictly invoked only via authenticated operator-confirmed Control Service requests.
- **Two-step operator-confirmed merge command (`control-api-and-interfaces`):**
  - Add `ControlService.merge_run_prs(auth, run_id, *, confirm: bool = False, idempotency_key: str | None = None)` and `POST /api/v1/runs/{run_id}/merge` (`control` scope, `Idempotency-Key` supported, OpenAPI documented).
  - Step 1 (`confirm=false`): runs live preflight checks across all PRs in `cross_repo.merge_order` (`git merge-tree` conflict check + provider `get_pr_status`) and returns readiness, merge order, per-repo status, and blockers without mutating any remote repo.
  - Step 2 (`confirm=true`): re-runs all preflight checks (aborts before merging ANY repo if any PR has conflicts or is unmergeable), merges PRs sequentially in `merge_order` (idempotently skipping already-merged PRs, stopping immediately on error), marks the run `merged`, posts a summary comment to the tracker, and immediately unblocks dependent tasks waiting on this task.
- **Two-step Merge button across operator surfaces (`control-api-and-interfaces`):**
  - **Herdr panel (`clients/herdr-mod/main.js`):** `Merge PRs` button -> live preflight + inline `Confirm Merge` / `Cancel` confirmation bar showing merge order and blockers.
  - **Web UI (`autofixer/control/web/app.js`):** `Merge PRs` button -> live preflight + inline `Confirm Merge` / `Cancel` confirmation panel.
  - **Telegram (`autofixer/workflows/supervisor.py`, `autofixer/messengers/base.py`, `autofixer/messengers/telegram.py`):** inline `Смерджить PR` button on ready-PR alerts -> preflight reply with `Подтвердить мердж` / `Отмена` inline buttons.

## Capabilities

### New Capabilities
- None (extends existing core capabilities cleanly).

### Modified Capabilities
- `multi-repo-vcs`: Add provider PR status inspection and explicit operator-triggered sequential multi-repo PR merge while strictly prohibiting autonomous auto-merge.
- `control-api-and-interfaces`: Add two-step confirmed `POST /api/v1/runs/{run_id}/merge` Control API endpoint, post-merge hooks (status update, tracker comment, dependency unblocking), and two-step Merge controls in Web UI, Herdr mod, and Telegram.

## Impact

- `autofixer/vcs/hosting/base.py`, `bitbucket.py`, `forgejo.py`, `github.py`: `PRStatus`, `parse_pr_number`, `get_pr_status`, `merge_pr`.
- `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/cli.py`: `merge_run_prs`, `POST /api/v1/runs/{run_id}/merge`, OpenAPI entry, post-merge hook wiring (tracker comment + unblock waiting dependencies).
- `autofixer/control/web/app.js`, `autofixer/control/web/style.css`, `clients/herdr-mod/main.js`: two-step `Merge PRs` -> preflight -> `Confirm Merge` / `Cancel` controls.
- `autofixer/workflows/supervisor.py`, `autofixer/messengers/base.py`, `autofixer/messengers/telegram.py`: two-step inline Telegram buttons (`merge_ask:<run_id>` -> `merge_confirm:<run_id>` / `merge_cancel:<run_id>`).
- `tests/vcs/test_hosting_and_runners.py`, `tests/control/test_control_api.py`, `tests/messengers/test_telegram_gateway.py`: contract tests for provider merge, two-step preflight/confirm, conflict abort, post-merge unblocking, and Telegram confirmation flow.

## Out of Scope / Deferred

- Autonomous or unattended auto-merge remains permanently prohibited.
- Automated staging deployment hooks remain separate and deferred.
