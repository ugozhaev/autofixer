# Design: Operator-Confirmed PR Merge Chain

## Context

See `proposal.md` for motivation. All operator actions already flow through `ControlService` (`autofixer/control/service.py`), exposed over HTTP (`/api/v1/*` in `autofixer/control/http.py`), consumed by Web UI, Herdr mod (`clients/herdr-mod/main.js`), and Telegram (`autofixer/messengers/base.py` + `telegram.py`).

## Goals / Non-Goals

**Goals:**
- Provide a single, safe, auditable, two-step confirmed PR merge workflow across Bitbucket, Forgejo/Gitea, and GitHub.
- Enforce live pre-merge conflict (`git merge-tree`) and remote PR mergeability checks immediately before merging ANY repository in a multi-repo chain.
- Run deterministic post-merge hooks (mark run `merged`, post tracker comment, unblock waiting dependent tasks) right after the final PR merges.

**Non-Goals:**
- Zero autonomous or scheduled merging (workers and supervisors never have merge authority).
- No force-merging or bypassing remote branch protection rules.

## Decisions

### 1. Hosting provider contract (`autofixer/vcs/hosting/`)
- Add `PRStatus(state: str, mergeable: bool, merged: bool, number: int, title: str = "")` and `parse_pr_number(pr_url: str) -> int` in `base.py` (extracts trailing integer ID from `/pull-requests/<n>`, `/pulls/<n>`, `/pull/<n>`).
- Implement `get_pr_status(repo_cfg, pr_url) -> PRStatus` and `merge_pr(repo_cfg, pr_url) -> dict[str, Any]` on:
  - `BitbucketHostingProvider`: `GET /repositories/{repo}/pullrequests/{id}` (`state == "MERGED"` -> merged; `state == "OPEN"` -> open); `POST /repositories/{repo}/pullrequests/{id}/merge` with `{"merge_strategy": "merge_commit", "close_source_branch": False}`.
  - `ForgejoHostingProvider`: `GET /repos/{repo}/pulls/{id}` (`merged`, `mergeable`, `draft`, `state`); `POST /repos/{repo}/pulls/{id}/merge` with `{"Do": "merge"}`.
  - `GitHubHostingProvider`: `GET /repos/{repo}/pulls/{id}` (`merged`, `mergeable`, `draft`, `state`); `PUT /repos/{repo}/pulls/{id}/merge` with `{"merge_method": "merge"}`.

### 2. Service API & Post-Merge Hook (`autofixer/control/service.py`, `http.py`, `cli.py`)
- Inject optional `hosting_factory: Callable[[str], Any] | None = None` and `merge_post_hook: Callable[[str, str, dict[str, str], str], dict[str, Any]] | None = None` into `ControlService`.
- Add `ControlService.merge_run_prs(auth, run_id, *, confirm: bool = False, idempotency_key: str | None = None) -> dict[str, Any]`:
  - Enforce `self._require_scope(auth, "control")`.
  - Load `run = self.store.get_run(run_id)` and `profile = self.profiles.get(run["project_id"])`; validate `pr_urls` is non-empty.
  - Determine ordered repo list: `[a for a in profile.cross_repo.merge_order if a in pr_urls] + [a for a in sorted(pr_urls) if a not in profile.cross_repo.merge_order]`.
  - Run preflight across every repo in order:
    1. `check_merge_conflicts(repo_cfg, run["branch"], fetch=True)` (skipping gracefully if branch ref is absent locally, relying on provider status).
    2. `provider.get_pr_status(repo_cfg=repo_cfg, pr_url=pr_urls[alias])`.
    3. Collect blockers (`has_conflicts`, `draft`, `not mergeable`, `state not in open/merged`).
  - If `not confirm`: return `{confirmed: False, ready: not blockers, run_id, project_id, task_key, branch, order, repos, blockers}` without side effects.
  - If `confirm`: wrap in `self._run_idempotent(f"merge:{run_id}", idempotency_key, _do)`:
    - If `blockers`: return `{confirmed: True, merged: False, ready: False, order, repos, blockers}` before merging ANY repo.
    - Loop over `order`: if already merged (`status.merged or conflict.already_merged`), record `status="already_merged"`; else call `provider.merge_pr(repo_cfg=repo_cfg, pr_url=pr_urls[alias])`. On exception, stop immediately and return partial results (`merged: False, error: ...`).
    - Once ALL repos are merged: update run status to `"merged"` in `state.db`, emit `pr_merged` journal event with `actor=auth.actor`, invoke `merge_post_hook(project_id, task_key, pr_urls, auth.actor)` (posts Russian tracker comment + unblocks waiting dependent tasks to `todo`), and return `{confirmed: True, merged: True, order, results, post_merge}`.
- Add `POST /api/v1/runs/{run_id}/merge` in `autofixer/control/http.py` and register it in `build_openapi_spec()`.

### 3. Two-step UX across Herdr, Web UI, and Telegram
- **Herdr (`clients/herdr-mod/main.js`):** track `this._mergePending[run_id] = {loading, preflight, error}`. Clicking `Merge PRs` runs `POST /api/v1/runs/{id}/merge` with `{confirm: false}` and reveals inline confirmation bar (`Order: web -> mcp` + `Confirm Merge` + `Cancel`, or red blocker text). Clicking `Confirm Merge` sends `{confirm: true}` and refreshes.
- **Web UI (`autofixer/control/web/app.js`):** same inline two-step `Merge PRs` -> preflight summary -> `Confirm Merge` / `Cancel` box per published run with `pr_urls`.
- **Telegram (`autofixer/messengers/base.py`, `telegram.py`, `workflows/supervisor.py`):**
  - Extend `OutgoingReply` with optional `buttons: tuple[tuple[str, str], ...] = ()` (list of `(label, callback_data)` rendered as an inline keyboard row).
  - On ready-PR notifications in `SupervisorEngine`, attach `("Смерджить PR", f"merge_ask:{rid}")` (note: Telegram `callback_data` max 64 bytes -> `run_id` UUID is 36 bytes + 10-byte prefix = 46 bytes, fits cleanly!).
  - `merge_ask:<run_id>` calls `merge_run_prs(..., confirm=False)` and returns preflight summary + buttons `[("Подтвердить мердж", f"merge_confirm:{run_id}"), ("Отмена", f"merge_cancel:{run_id}")]`.
  - `merge_confirm:<run_id>` calls `merge_run_prs(..., confirm=True)` and replies with the merge + unblock outcome.
  - `merge_cancel:<run_id>` replies `Мердж отменён.` without touching anything.

## Risks / Trade-offs

- **Partial multi-repo merge if repo 2 fails after repo 1 merges** → Mitigated by running full preflight (conflict + remote status) on ALL repos BEFORE merging repo 1, merging in `merge_order`, and returning exact per-repo status so retrying `Confirm Merge` skips repo 1 idempotently and merges repo 2.
- **Telegram callback data 64-byte limit** → Verified: `"merge_confirm:"` (14 bytes) + 36-char UUID = 50 bytes <= 64 bytes.
