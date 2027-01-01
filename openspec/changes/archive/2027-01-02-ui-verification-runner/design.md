# Design: Autonomous Browser UI Verification

## Context

See `proposal.md` for motivation and live measurements (roughly one third of recent merged tasks touch frontend views/JS/CSS; staging branch divergence means some projects can verify UI live on staging for clean patches while needing post-merge production UI checks for diverged patches or stagingless projects).

Autofixer already provides:
- `AutonomyPolicy` in `autofixer/core/models.py` & `autofixer/core/profiles.py`,
- `run_external_check_hook` in `autofixer/workflows/hooks.py`,
- Pre-merge hook execution in `autofixer/workflows/engine.py`,
- Post-merge periodic verification in `autofixer/workflows/supervisor.py`,
- `get_delivery_events_for_runs` & `build_delivery_status` in `autofixer/observability/store.py` & `autofixer/core/summary.py`,
- Telegram Bot API client in `autofixer/messengers/telegram.py`.

## Goals / Non-Goals

**Goals:**
- Universal, zero-domain-logic browser UI verification contract in Autofixer core supporting **both** pre-merge staging checks and post-merge production checks.
- Strictly path-gated (`ui_path_patterns`) so backend-only changes never incur browser startup overhead.
- Explicit distinction between real UI defects (`ok=False`) and expired browser sessions (`auth_expired=True`) or transient infra/network errors (`infra_error=True`), so expired cookies never cause false reverts or pause auto-merge.
- Safe soft-mode default (`ui_post_merge_hard_gate = False`) on production: alert with screenshot + bounded single rework, with opt-in hard gate once calibrated.
- Safe artifact handling for screenshots (strict containment under `<state_dir>/ui-artifacts/<run_id>/`, no symlinks, no path traversal, bounded retention via supervisor cleanup).

**Non-Goals:**
- Shipping Playwright, Chromium, or any project-specific URLs/credentials/route maps inside the public `autofixer` repository.
- Allowing autonomous production clicks on destructive/billing/mutating actions (enforced by external production runner policy; staging runner may perform full interactions on isolated test environments).
- Pixel-by-pixel visual regression diffing.

## Decisions

### 1. Profile Configuration (`autofixer/core/models.py`, `autofixer/core/profiles.py`)
Add optional fields to `AutonomyPolicy` (all defaulting to disabled/safe values for 100% backwards compatibility):
- `ui_path_patterns: tuple[str, ...] = ()` — validated via existing `_check_glob_list(..., allow_empty=True)`.
- `ui_stage_verify_cmd: str = ""` — external pre-merge browser verification command.
- `ui_post_merge_cmd: str = ""` — external post-merge browser verification command.
- `ui_verify_timeout_s: int = 180` — bounded positive int `<= 600`.
- `ui_post_merge_delay_min: int = 10` — positive int (minutes after merge to allow prod deploy to settle).
- `ui_post_merge_always: bool = False` — if `False`, skip `ui_post_merge_cmd` when `ui_stage_verify` already confirmed live (`skipped != True`) on the same run; if `True`, always verify on prod too.
- `ui_post_merge_hard_gate: bool = False` — if `False`, UI failure on prod alerts + requeues once without tripping `auto_merge_paused` or opening a revert PR; if `True`, triggers circuit breaker and revert PR like `post_merge_check_cmd`.

**Alternative considered:** Multiplexing UI checks inside `post_merge_check_cmd`. Rejected because server-log checks and browser checks have different applicability (UI files only), different failure semantics (soft-rollout vs hard circuit breaker, auth cookie expiry vs SSH failure), and deserve distinct visibility in `delivery_status`.

### 2. Extended Hook Result & Safe Screenshot Containment (`autofixer/workflows/hooks.py`)
Extend `ExternalHookResult` with:
- `auth_expired: bool = False`
- `skipped: bool = False`
- `screenshots: tuple[str, ...] = ()`

Add helper `validate_hook_screenshots(raw_paths: Any, screenshots_dir: Path | None) -> tuple[str, ...]`:
- Only accepts basenames / relative paths resolving strictly inside `screenshots_dir.resolve()`, existing regular non-symlink files, extension in `{".png", ".jpg", ".jpeg", ".webp"}`, max 5 files, max 5 MB each.
- Stores only validated relative filenames (e.g. `"fail_tool_55.png"`) in journal events and `ExternalHookResult.screenshots`.
- When `verdict.get("auth_expired")` is `True` and `not ok`: set `auth_expired=True` and `infra_error=True`.

Add helper `match_ui_files(files_by_repo_or_list, patterns: tuple[str, ...]) -> list[str]` reusing `path_matches_any` from `autofixer/vcs/workspace.py` (matching both repo-qualified `web/app/view/...` and repo-relative `app/view/...` paths).

### 3. Pre-Merge Staging UI Check (`autofixer/workflows/engine.py`)
- Runs immediately after `stage_verify_cmd` passes (or after `review` + pre-conflict check when `stage_verify_cmd` is unset).
- Guarded by `profile.autonomy.ui_stage_verify_cmd` AND `ui_files = match_ui_files(...)`.
- Creates `<state_dir>/ui-artifacts/<run_id>/` (when `state_dir` is available via `self.ui_artifacts_root` or derived from `store.db_path.parent / "ui-artifacts"`).
- Sends stdin JSON: `project_id`, `board_id`, `task_key`, `task_title`, `task_description` (sanitized), `summary` (agent fix summary), `run_id`, `attempt`, `files`, `ui_files`, `unified_diff`, `screenshots_dir`.
- Branches:
  - `not hook_res.ok and (hook_res.auth_expired or hook_res.infra_error)`:
    - If `hook_res.auth_expired`: set `outage_alert:ui_auth:{profile.id}` flag (read by supervisor to send 1 deduplicated Telegram alert).
    - Call `_defer_for_infra(stage_name="ui_stage_verify", ...)` preserving workspace/checkpoint and keeping `internal_tasks.stage = "ready"`.
  - `hook_res.ok`:
    - Clear `outage_alert:ui_auth:{profile.id}`.
    - Emit `ui_stage_verify` with state `"info"` if `hook_res.skipped` else `"confirmed"`, storing `ok`, `skipped`, `summary`, `details`, `screenshots`.
  - `not hook_res.ok` (genuine UI failure):
    - Emit `ui_stage_verify` `"rejected"` with `summary`, `details`, `screenshots`.
    - Append feedback to `handoff_summary` and `history`, and continue fix loop within `max_attempts` (exact same loop as `stage_verify`).

### 4. Post-Merge Production UI Check (`autofixer/workflows/supervisor.py`)
Add Step 3d in `SupervisorEngine.sweep()` (after Step 3c):
- Scans recent `merged` runs (`limit=40`, `elapsed_min <= 7 days`).
- Checks `prof.autonomy.ui_post_merge_cmd`, `prof.autonomy.ui_path_patterns`, and `elapsed_min >= prof.autonomy.ui_post_merge_delay_min`.
- Computes `ui_files = match_ui_files(diff_files, prof.autonomy.ui_path_patterns)`. Skips if empty.
- Deduplication flag: `supervisor:ui_post_merge:<run_id>`. Backoff flag: `ui_post_merge_backoff:<run_id>`.
- If `not prof.autonomy.ui_post_merge_always`: inspects `ui_stage_verify` events for `rid`; if a `confirmed` event with `skipped != True` already exists, marks `supervisor:ui_post_merge:<rid> = "covered_by_staging"` and skips redundant prod run.
- Executes `run_external_check_hook(prof.autonomy.ui_post_merge_cmd, payload, timeout_s=prof.autonomy.ui_verify_timeout_s)` with `screenshots_dir = state_dir / "ui-artifacts" / rid`.
- Branches:
  - `hook_res.auth_expired`:
    - Set `outage_alert:ui_auth:<pid>` and emit deduplicated Telegram alert (`supervisor:notified:ui_auth:<pid>`) instructing the operator to refresh browser auth.
    - Set `ui_post_merge_backoff:<rid>` (or mark `skipped_outage` after 24h), emit `ui_post_merge` `"deferred"` (`auth_expired=True`). NEVER trip circuit breaker or revert.
  - `hook_res.infra_error`:
    - Same exponential backoff up to 24h (`ui_post_merge_backoff:<rid>`), emit `ui_post_merge` `"deferred"`. NEVER trip circuit breaker or revert.
  - `hook_res.ok`:
    - Clear `ui_post_merge_backoff:<rid>`, delete `outage_alert:ui_auth:<pid>` and `supervisor:notified:ui_auth:<pid>`, set `supervisor:ui_post_merge:<rid> = "skipped" if hook_res.skipped else "ok"`, emit `ui_post_merge` (`"info"` if skipped else `"confirmed"`).
  - `not hook_res.ok` (genuine UI failure):
    - Clear backoff, set `supervisor:ui_post_merge:<rid> = "fail"`, emit `ui_post_merge` `"rejected"` with `screenshots`.
    - Attach failure details to `task_context.handoff_summary` and bounded single requeue (`supervisor:ui_post_merge_requeue:<pid>:<tk>`) -> `ready` (or `needs_attention` if already requeued once).
    - If `prof.autonomy.ui_post_merge_hard_gate`: also set `auto_merge_paused:<pid>` and run `create_revert_pr_chain` (persisting `pending_revert:<rid>` on transient error).
    - Send deduplicated Telegram notification (`supervisor:ui_post_merge_alert:<rid>`) using `notify_photo_fn(photo_path, caption)` when a screenshot exists (falling back to `notify_fn(caption)`).

Also in Step 0a1: check `outage_alert:ui_auth:<pid>` flags from engine pre-merge runs so expired staging UI auth alerts the operator immediately.
Also in Step 4 (`_cleanup_workspaces_and_orphans`): prune `<state_dir>/ui-artifacts/<run_id>/` directories older than 14 days (or 2 days on aggressive disk cleanup) so screenshots never grow unbounded.

### 5. Explicit Consumer Audit (All Readers, Storage, API, and UI Surfaces)
- **`autofixer/observability/store.py`:**
  - `get_delivery_events_for_runs`: add `'ui_stage_verify'` and `'ui_post_merge'` to the stage filter list!
  - `count_post_merge_checks`: stays strictly on `stage = 'post_merge_check'` (server log checks) so soft-mode UI rollout does not distort existing server reliability counters.
- **`autofixer/core/summary.py` (`build_delivery_status`):**
  - Parse `ui_stage_verify` and `ui_post_merge` events into `delivery_status["ui_verify"]`:
    `{"status": "passed|failed|deferred|auth_expired|skipped|pending|none", "phase": "staging|prod|", "summary": ..., "screenshots": [...], "at": ...}`.
  - Pass `ui_verify_enabled: bool` from `service.py` (when `ui_stage_verify_cmd` or `ui_post_merge_cmd` is configured).
  - Badge precedence:
    - Real `post_merge_check` failure / revert still takes top priority (`Прод ✗`).
    - If `ui_verify.status == "failed"`: badge `"UI ✗"`, tone `"problem"`.
    - If `ui_verify.status == "auth_expired"`: badge `"UI 🔑"`, tone `"attention"`.
    - If `ui_verify.status == "deferred"`: badge `"UI ⏳"`, tone `"attention"`.
    - If `is_merged` and `pm_status == "passed"` and `ui_verify.status == "passed"`: keep `"Прод ✓ 2/2 · UI ✓"` (or concise badge + dedicated `UI ✓` step in the delivery strip!).
- **`autofixer/control/http_server.py` + `autofixer/control/service.py`:**
  - Add `GET /api/v1/runs/{run_id}/ui-artifacts/{filename}` (`read` scope) resolving strictly inside `<state_dir>/ui-artifacts/<run_id>/`, verifying no traversal/symlinks and valid image extension, streaming bytes with proper `Content-Type`.
- **`autofixer/messengers/telegram.py` + `autofixer/cli.py`:**
  - Add `send_photo(chat_id, photo_path, caption)` using standard stdlib `multipart/form-data` POST to Telegram `sendPhoto` (zero external dependencies!), wired into `SupervisorEngine(..., notify_photo_fn=...)` with automatic fallback to `send_message`.
- **Web UI (`autofixer/control/web/app.js`) & Herdr Mod (`clients/herdr-mod/main.js`):**
  - Render optional 5th step (`UI ✓` / `UI ✗` / `UI ⏳` / `UI 🔑` / `UI —`) in the delivery strip whenever `ds.ui_verify && ds.ui_verify.status !== "none"`.
  - In Web UI detail card, show clickable screenshot thumbnails/links using `/api/v1/runs/{run_id}/ui-artifacts/{name}`.

### 6. External Runner Architecture (Strictly Outside Public Repo)
For target projects (configured under `~/.config/autofixer/checks/`):
- Node.js runner using `playwright-core` installed in `~/.local/share/autofixer/ui-runner/` + host `/usr/bin/google-chrome` (headless).
- Credentials / browser session stored strictly under `~/.config/autofixer/secrets/` (`chmod 600`), supporting:
  - Playwright `storageState` JSON (cookies + localStorage), OR
  - Automated login via configured login URL + credentials with session caching into `storageState`.
- Two-layer verification per run:
  1. **Route & health smoke:** maps `ui_files` → target URLs via an external JSON route map, loads each page with auth, checks no redirect to login (`auth_expired: true`), HTTP `< 400`, no failed API XHR (`>= 500`), zero uncaught `pageerror` / fatal console errors, non-empty rendered content.
  2. **Task scenario check:** when the ticket describes a specific UI interaction (e.g. input validation, accordion/menu state, filter/sort selection), runs safe UI assertions (full interactions on staging; strictly read-only / non-destructive client interactions on production, blocking submit/delete/payment/launch buttons) and captures a failure screenshot into `screenshots_dir`.

## Risks / Trade-offs

- **[Risk] Staging `develop` branch diverges from `origin/master` (~85% of recent web patches).** → Mitigation: Staging UI hook returns `{"ok": true, "skipped": true, "summary": "staging diverged"}` when patch couldn't apply to live vhost; supervisor automatically runs `ui_post_merge_cmd` on production after merge when `ui_stage_verify` was skipped.
- **[Risk] Flaky browser selectors or third-party scripts on production causing false alerts.** → Mitigation: Default `ui_post_merge_hard_gate = False` (soft mode: alert + screenshot + rework, never trips circuit breaker or opens revert PR); filter benign third-party analytics console errors in the external runner; classify timeouts/network errors as `infra_error=True`.
- **[Risk] Expired browser session cookies halting delivery.** → Mitigation: Explicit `auth_expired=True` verdict defers check cleanly, alerts the operator once in Telegram (`UI 🔑`), and never pauses `auto_merge` or creates revert PRs.
- **[Risk] Unbounded screenshot disk growth.** → Mitigation: Strict 5-file / 5MB cap per run + 14-day (2-day aggressive) pruning in `_cleanup_workspaces_and_orphans`.
