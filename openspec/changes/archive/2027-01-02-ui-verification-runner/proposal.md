# Proposal: Autonomous Browser UI Verification (Pre-Merge Staging & Post-Merge Production)

## Why

Roughly one third of recent autonomously merged fixes touch frontend views, templates, JS, or CSS, yet existing pre-merge (`stage_verify_cmd`) and post-merge (`post_merge_check_cmd`) hooks only check PHP/unit tests, landing-page HTTP status, and server error logs. Real browser regressions (blank renders, broken forms/menus, uncaught JS console errors, failed XHR calls, or unfixed UI bug behavior) go undetected until a user reports them.

Furthermore, live measurements show that when a staging server tracks a diverged integration branch, many patches fall back to isolated non-HTTP verification before merge — while projects with a clean staging host can test UI changes safely (including mutating actions) before merge. Supporting **both** pre-merge staging UI checks and post-merge production UI checks (with safe read-only / non-destructive verification and soft-gate rollout) closes the gap universally across all projects without embedding any project-specific URLs or credentials into the Autofixer core.

## What Changes

1. **Universal UI Verification Policy in `[project.autonomy]` (`autofixer/core/models.py`, `autofixer/core/profiles.py`):**
   - Add optional, operator-configured fields:
     - `ui_path_patterns: tuple[str, ...]` — glob patterns defining which touched files qualify a task for browser UI verification (e.g., `**/view/**`, `**/template/**`, `**/*.js`, `**/*.css`, `**/*.vue`, `**/*.tsx`). Non-UI tasks skip browser hooks completely.
     - `ui_stage_verify_cmd: str` — external browser verification command run before PR publication when a patch touches `ui_path_patterns` (can test against a staging host before merge).
     - `ui_post_merge_cmd: str` — external browser verification command run by the supervisor after merge (at `ui_post_merge_delay_min`, default `10` min) when a merged patch touches `ui_path_patterns`.
     - `ui_verify_timeout_s: int` (default `180`, max `600`).
     - `ui_post_merge_hard_gate: bool` (default `False` — soft rollout: sends operator alert with screenshot path/summary and requeues once for rework WITHOUT tripping `auto_merge_paused` or opening a revert PR; when `True`, behaves as a hard gate like `post_merge_check_cmd`).
2. **Extended External Hook Verdict Contract (`autofixer/workflows/hooks.py`):**
   - Extend `ExternalHookResult` with optional `auth_expired: bool = False`, `skipped: bool = False`, and `screenshots: tuple[str, ...] = ()` parsed from hook JSON stdout (`{"ok": bool, "summary": str, "details": str, "infra_error": bool, "auth_expired": bool, "skipped": bool, "screenshots": [...]}`).
   - Pass enriched task context (`task_title`, `task_description`, `summary`, `ui_files`, `files`, `unified_diff` / `diff_text`, `screenshots_dir`) on stdin so external browser runners know both what pages were touched and what bug scenario to verify.
3. **Pre-Merge Staging UI Gate (`autofixer/workflows/engine.py`):**
   - After `stage_verify_cmd` passes (or after `review` when `stage_verify_cmd` is unset), if `ui_stage_verify_cmd` is set and the patch matches `ui_path_patterns`, run `ui_stage_verify_cmd`.
   - `ok=True` (or `skipped=True`, e.g., when staging branch diverged) emits `ui_stage_verify` `confirmed` / `info` and proceeds.
   - `auth_expired=True` or `infra_error=True` defers cleanly (`deferred_infra` + deduplicated `outage_alert:ui_auth:<project_id>` on expired session) without burning attempts.
   - Genuine UI failure (`ok=False, infra_error=False, auth_expired=False`) feeds failure summary/details back into the fix loop within `max_attempts` so the worker fixes the UI defect before publication.
4. **Post-Merge Production UI Verification (`autofixer/workflows/supervisor.py`):**
   - Add Step 3d in `SupervisorEngine.sweep()`: for recently merged runs touching `ui_path_patterns` where `ui_post_merge_cmd` is configured and `elapsed_min >= ui_post_merge_delay_min` (skipping if `ui_stage_verify` already ran live and confirmed on staging unless `ui_post_merge_always=True` or staging skipped).
   - `auth_expired=True`: emit `ui_post_merge` `deferred`, set `outage_alert:ui_auth:<project_id>` with a single Telegram alert asking the operator to refresh browser auth, back off without tripping `auto_merge_paused` or opening a revert PR.
   - `infra_error=True`: defer with exponential backoff up to 24h (`ui_post_merge_backoff:<run_id>`), identical to `post_merge_check_cmd`.
   - Genuine UI failure (`ok=False`): emit `ui_post_merge` `rejected`, send Telegram notification (attaching screenshot photo when available via Telegram `sendPhoto`, falling back to text), attach failure report to `task_context`, requeue once for rework; trip circuit breaker / create revert PR ONLY when `ui_post_merge_hard_gate = True`.
5. **Control API, Delivery Status, Telegram Photo Support, Web UI & Herdr Mod (`autofixer/core/summary.py`, `autofixer/observability/store.py`, `autofixer/control/service.py`, `autofixer/messengers/telegram.py`, `autofixer/control/web/app.js`, `clients/herdr-mod/main.js`):**
   - Include `ui_stage_verify` and `ui_post_merge` in `get_delivery_events_for_runs` and `build_delivery_status` (`delivery_status.ui_verify`: `passed` / `failed` / `deferred` / `auth_expired` / `skipped` / `pending` / `none`, concise badges `UI ✓`, `UI ✗`, `UI ⏳`, `UI 🔑`).
   - Add optional `photo_path` support to Telegram notifications so UI failure screenshots are delivered directly to the operator chat.
   - Add a controlled screenshot read endpoint (`/api/v1/runs/{run_id}/artifacts/{name}`) or safe artifact serving for the Web UI task card.
6. **External Browser Runner (Strictly Outside Public Repo):**
   - Build a reusable external Playwright/Chromium runner script under `~/.config/autofixer/checks/` using the host's installed `google-chrome` + `playwright-core`, reading operator-supplied auth (`storageState` JSON or login credentials under `~/.config/autofixer/secrets/`, `0600`), performing:
     - Route resolution from touched UI files + authenticated page render + HTTP/XHR/console-error assertions,
     - Optional scenario check based on the ticket's UI behavior (strictly non-destructive on production; full interaction allowed on staging),
     - Screenshot capture on failure (and optional proof screenshot on pass).

## Capabilities

### New Capabilities
- `ui-verification`: Path-gated external browser UI verification before merge (staging) and after merge (production), with authenticated session expiry handling (`auth_expired`), screenshot artifact capture, soft-vs-hard post-merge failure policies, and UI delivery telemetry.

### Modified Capabilities
- `autonomous-staging-and-safe-merge`: Extend `AutonomyPolicy` hook configuration and `ExternalHookResult` contract to support `ui_path_patterns`, `ui_stage_verify_cmd`, `ui_post_merge_cmd`, `auth_expired`, `skipped`, and `screenshots`.
- `control-api-and-interfaces`: Surface `delivery_status.ui_verify` state/badges (`UI ✓`, `UI ✗`, `UI ⏳`, `UI 🔑`), screenshot summaries, and UI auth-expiry alerts across Control API, Web UI, Herdr mod, and Telegram.

## Impact

- **Core files:** `autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/workflows/hooks.py`, `autofixer/workflows/engine.py`, `autofixer/workflows/supervisor.py`, `autofixer/observability/store.py`, `autofixer/core/summary.py`, `autofixer/control/service.py`, `autofixer/messengers/telegram.py`, `autofixer/cli.py`, `autofixer/control/web/app.js`, `clients/herdr-mod/main.js`.
- **Database schema:** Zero SQLite schema migrations needed (uses existing `events`, `runtime_flags`, and `task_context`, plus bounded screenshot files under `<state_dir>/ui-artifacts/<run_id>/`).
- **Out of scope for core:** Any project-specific URLs, login flows, route maps, cookies, or credentials (strictly external under `~/.config/autofixer/`). Automated visual pixel-diffing across arbitrary pages is deferred.
