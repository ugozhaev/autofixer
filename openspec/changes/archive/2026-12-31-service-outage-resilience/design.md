# Design: End-to-End Service & VPN Outage Resilience

## Context

See `proposal.md` for motivation and observed production failure modes (`THP-767` stuck on Bitbucket timeout during `auto_merge`, 29 runs stuck with empty `pr_urls` on SSH outage, `stage_verify_cmd` burning rework loops on staging SSH outages, `post_merge_check_cmd` falsely tripping circuit breakers on prod SSH timeouts, and `VpnPreflightError` crashing worker timer ticks).

Autofixer already runs two periodic systemd services (`autofixer-worker.timer` every 2m, `autofixer-supervisor.timer` every 3m) backed by SQLite WAL (`state.db` with `runs`, `events`, `internal_tasks`, `task_context`, `runtime_flags`, `pending_tracker_ops`). This design uses those existing loops and SQLite primitives rather than adding new background daemons or database tables.

## Goals / Non-Goals

**Goals:**
- Tolerate both brief network blips (seconds) and prolonged external outages (tens of minutes to many hours) across every external touchpoint: VPN/proxy, trackers, Git remotes, LLM providers, PR hosting APIs, staging servers, and prod log hosts.
- Never confuse an infrastructure outage with a code bug, test failure, or production regression.
- Never lose workspace edits, burn code-fix attempts, quarantine healthy tasks, or falsely revert healthy merges due to network/VPN/SSH downtime.
- Guarantee automatic completion of pending PR pushes, pending safe auto-merges, pending post-merge prod checks, and pending revert PRs once services return.

**Non-Goals:**
- Restarting host VPN clients, systemd network units, or external services.
- Retrying permanent 4xx client errors, authentication configuration errors, merge conflicts, or real code/test failures as infrastructure outages.
- Changing any SQLite table schema (all backoff/pending markers use existing `runtime_flags` + `events`).

## Decisions

### 1. Shared Error Classifier (`autofixer/core/resilience.py`)
- **Decision:** Introduce a small, zero-dependency pure module `autofixer/core/resilience.py` providing:
  - `ErrorKind = Literal["transient_infra", "auth_expired", "permanent"]`
  - `classify_error(exc: BaseException | None = None, *, text: str = "", returncode: int = 0, timed_out: bool = False, infra_flag: bool = False, llm_context: bool = False) -> ErrorKind`
  - `retry_transient(fn, *, max_attempts=3, delays=(1.0, 3.0), is_transient=..., sleep_fn=time.sleep)`
  - `compute_backoff_seconds(consecutive_failures: int, *, schedule=(120, 300, 900, 1800)) -> int` (`2m -> 5m -> 15m -> 30m` cap, unlimited repetitions)
  - Flag helpers (`read_backoff_flag` / `record_backoff_failure` / `clear_backoff_flag`) storing compact JSON `{"attempts": N, "retry_after": "<iso>", "reason": "...", "kind": "..."}` in `runtime_flags`.
- **Rationale:** Centralizes classification so hosting providers, hooks, engine, CLI, and supervisor all agree on what is transient infra, provider auth expiry, or permanent code/policy failure.
- **Transient signals:** `VpnPreflightError`, `TimeoutError`, `subprocess.TimeoutExpired`, `ConnectionError`, `urllib.error.URLError` (excluding `HTTPError` with status `< 500` except `408`/`429`), `HTTPError` with status `408/429/500/502/503/504`, `timed_out=True`, `infra_flag=True`, SSH exit code `255`, LLM provider quota/capacity/overloaded/empty author-container exits (`llm_context=True` with `exited with status 1` / `author container failed` / `quota` / `overloaded` / `capacity`), and transport substrings (`timed out`, `temporary failure in name resolution`, `could not resolve host`, `connection refused`, `connection reset`, `remote end closed`, `network is unreachable`, `no route to host`, `bad gateway`, `service unavailable`, `gateway timeout`, `proxy`, `vpn`, `ssl: unexpected_eof`, `rate limit`).
- **Auth-expired signals (`llm_context=True`):** `unauthorized`, `invalid_api_key`, `invalid api key`, `token expired`, `login required`, `authentication failed`, `not logged in`, `account suspended`, `insufficient_quota` / `billing` (on LLM providers) -> `"auth_expired"`. Triggers immediate deduplicated operator alert AND sets global `infra_backoff:llm` so tasks wait cleanly without burning attempts or moving to `needs_attention`.
- **Global LLM backoff (`infra_backoff:llm`):** When an in-run LLM call exhausts all configured fallback tiers with `transient_infra` or `auth_expired`, set both per-task `infra_backoff:<project>:<task>` and global `infra_backoff:llm` (`2m -> 5m -> 15m -> 30m`). Worker skips claiming new LLM tasks while `infra_backoff:llm` is active (while supervisor continues pushing PRs, auto-merging ready PRs, and running post-merge checks independently), and clears `infra_backoff:llm` on the next successful LLM call.
- **Permanent signals:** HTTP `400/401/403/404/409/422` (outside `llm_context`), code/lint/test failures, merge conflicts, policy/forbidden-topic/forbidden-path errors.
- **Alternative considered:** Separate retry logic in each module. Rejected because inconsistent classification caused `post_merge_check` and `stage_verify` to diverge.

### 2. Hook Contract Extension (`autofixer/workflows/hooks.py`)
- **Decision:** Add `infra_error: bool = False` to `ExternalHookResult`.
  - When stdout contains JSON `{"ok": false, "infra_error": true, ...}`, set `infra_error=True`.
  - When `timed_out=True`, `OSError` prevents starting the process, or `ok=False` and `classify_error(text=summary + "\n" + details, returncode=proc.returncode, timed_out=timed_out) == "transient_infra"`, automatically set `infra_error=True` even for hooks that don't emit the new field.
- **Rationale:** 100% backwards-compatible with existing external hooks, while allowing hooks like `th_stage_verify.py` / `th_post_merge_check.py` to signal infra issues explicitly (e.g., SSH timeout, dirty staging tree lock).

### 3. Short In-Process Retries & Idempotent `open_draft_pr` (`autofixer/vcs/hosting/`)
- **Decision:**
  - Wrap `urllib.request.urlopen` in `BitbucketHostingProvider._request`, `ForgejoHostingProvider._request`, and `GitHubHostingProvider._request` with `retry_transient(..., max_attempts=3, delays=(1.0, 3.0))` (skipped when `self._http_call` test double is injected unless testing retries explicitly via `retry_delays` param).
  - Wrap `push_branch_for_pr` in `autofixer/vcs/hosting/base.py` with `retry_transient(..., max_attempts=3, delays=(2.0, 5.0))` for transient Git transport errors.
  - Add `find_open_pr(repo_cfg, branch)` lookup to Bitbucket, Forgejo, and GitHub providers and call it inside `open_draft_pr` before/after POST failure (e.g. if POST timed out or returned "already exists" 400/409/422) so retrying `open_draft_pr` across minutes or hours is strictly idempotent and never opens duplicate PRs.

### 4. Worker & Engine Long-Outage Deferral (`autofixer/cli.py`, `autofixer/workflows/engine.py`)
- **Decision:**
  - **VPN preflight (`cli.py`):** Catch `VpnPreflightError` around `executor.preflight()`, emit a deduplicated `vpn_unavailable` event/alert (`runtime_flags` key `outage_alert:vpn:<day_hour>` or active-outage flag cleared on recovery), and return summary `{"status": "vpn_unavailable", "error": ...}` with exit code `0`.
  - **In-run infra errors (`engine.py`):**
    - On workspace setup (`open_multi_repo_workspace` git fetch failure), LLM call (`edit` / `review` `OSError` / `TimeoutExpired`), or `stage_verify_cmd` (`hook_res.infra_error == True`):
      - Classify with `classify_error(...)`.
      - If `transient_infra`: save current `task_context` (preserving workspace & partial edits!), record `runs.status = "deferred_infra"`, emit stage event with `state = "deferred"`, record exponential backoff in `runtime_flags` (`infra_backoff:<project_id>:<task_key>`), return `WorkflowOutcome(status="deferred_infra", ...)`.
      - `_apply_outcome_to_board` in `cli.py` keeps `internal_tasks.stage = "ready"` (never `needs_attention`, never quarantines!) and clears `infra_backoff:<project_id>:<task_key>` on any non-infra outcome.
    - In `cli.py` candidate loop: skip any candidate whose `infra_backoff:<project_id>:<task_key>` has `retry_after > now` (without touching its stage or counting failures).

### 5. Supervisor Durable Multi-Hour Delivery Completion (`autofixer/workflows/supervisor.py`)
- **Decision:** Add three focused, idempotent steps in `SupervisorEngine.sweep()` (all guarded by per-run exponential backoff flags in `runtime_flags` so multi-hour outages never flood logs/APIs):
  1. **Step 2a — Pending PR publication (`_recover_missing_prs`):**
     - Scans `published` runs (`limit=60`). If any repo in `run["repos"]` has `delivery.mode == "draft_pr"` and is absent from `run["pr_urls"]`, and the local branch exists (`git rev-parse --verify`), checks `delivery_backoff:pr:<run_id>`.
     - Calls `provider.open_draft_pr(...)` (idempotent push + PR create/find). On success: updates `runs.pr_urls_json`, clears backoff, emits `publish_pr` confirmed. On transient failure: updates backoff (`2m -> 5m -> 15m -> 30m`).
  2. **Step 2b — Pending safe auto-merge (`_retry_pending_auto_merges`):**
     - Scans `published` runs (`limit=60`) whose project has `auto_merge in ("all", "safe")` and circuit breaker NOT tripped.
     - Eligible for supervisor retry ONLY when:
       - `pr_urls` covers all `draft_pr` repos, AND
       - `stage_verify_cmd` is either empty OR the run has a `stage_verify` event with `state == "confirmed"`, AND
       - Either the run's latest `auto_merge` event was `rejected` with a `transient_infra` blocker (like `<urlopen error timed out>`) OR Step 2a just backfilled its PRs, AND
       - `evaluate_auto_merge_eligibility(...)` returns `eligible=True`, AND
       - `delivery_backoff:merge:<run_id>` is due.
     - Executes `execute_run_merge_chain(...)`. On `merged=True`: marks run `merged`, sets `internal_tasks.stage = "done"`, transitions board card to `DONE` via `safe_transition` outbox, emits `pr_merged`, clears backoff. On transient blocker: updates backoff. On permanent blocker (e.g. new conflict): clears backoff and lets existing Step 2 conflict detector handle rework.
  3. **Step 3b — Non-destructive post-merge check deferral & pending auto-revert:**
     - If `hook_res.infra_error` is `True`:
       - Do NOT set `supervisor:post_merge:<rid>:<window>`, do NOT set `auto_merge_paused:<pid>`, do NOT call `create_revert_pr_chain`, do NOT requeue task.
       - If elapsed time since `merged_at + window_min` exceeds 24 hours, stop retrying and mark `supervisor:post_merge:<rid>:<window> = "skipped_outage"` with an operator notice; otherwise record `post_merge_backoff:<rid>:<window>` (`2m -> 5m -> 15m -> 30m`), emit `post_merge_check` event with `state = "deferred"`, and continue.
     - When a genuine regression (`ok=False, infra_error=False`) triggers `create_revert_pr_chain` and `revert_info.get("ok")` is `False` due to transient error:
       - Persist `pending_revert:<run_id>` in `runtime_flags` (`{"project_id", "task_key", "reason"}`), and retry `create_revert_pr_chain` in sweep Step 3c with backoff until `revert_info["ok"] == True`, then delete `pending_revert:<run_id>` and emit `auto_revert` confirmed.

### 6. Explicit Consumer Audit (All Readers, Cleanup Paths, and UI Surfaces)
Every new/modified state and flag was audited across all consumers in the codebase:
- **New run status `deferred_infra`:**
  - `autofixer/control/service.py`:
    - `_PROBLEM_STATUSES`: must NOT include `deferred_infra`.
    - `resolve_effective_task_state`: map `st == "deferred_infra"` to `("ready", "queued")` (so feed counters, queue position, and filters treat it as queued, not problem!).
    - `canonical_task_status`: map `s == "deferred_infra"` to `"ready"`.
    - `list_tasks` / `get_task_detail`: `internal_tasks.stage` stays `"ready"`, matching `effective_status = "ready"`.
  - `autofixer/core/summary.py`:
    - `format_status_reason`: when `last_run_status == "deferred_infra"` (even when `simple_status == "ready"`), return `"Ожидает сервис / VPN"` so feed preview and task detail immediately explain why it is waiting.
    - `_STATUS_LABELS`: add `"deferred_infra": "Ожидает сервис"`.
  - `autofixer/workflows/supervisor.py`:
    - `_cleanup_workspaces_and_orphans`: must NEVER treat `deferred_infra` as terminal/failed cleanup-eligible! Because `internal_tasks.stage == "ready"` is already protected (`active_stages`), AND we explicitly exclude `deferred_infra` from `failed_cutoff_ts` pruning, preserved workspace edits survive multi-hour outages safely.
    - Stale run recovery (Step 1): only checks `("running", "in_progress", "in_review", "fixing")`, so `deferred_infra` is safely untouched.
  - `autofixer/cli.py`:
    - `_apply_outcome_to_board`: handle `outcome.status == "deferred_infra"` by keeping `internal_tasks.stage = "ready"` (no board mutation, no quarantine).
- **New event state `state = "deferred"` on `stage_verify` and `post_merge_check`:**
  - `autofixer/observability/store.py`:
    - `count_post_merge_checks`: already groups by `state` and counts only `confirmed` (`passed`) and `rejected` (`failed`)! Verify `total = passed + failed` so `deferred` events do NOT skew reliability counters (`прод ✓/✗`).
  - `autofixer/core/summary.py`:
    - `build_delivery_status`:
      - When `post_merge_check` has `state == "deferred"` (and no `rejected` check for that run), do NOT mark `pm_status = "failed"`! Mark `pm_status = "deferred"`, `badge = "Прод ⏳ (сервис)"`, `badge_tone = "attention"`, and record deferred note without counting it in `failed_cnt`.
      - When `stage_verify` has `state == "deferred"`, keep `stage_status = "deferred"` (not `"failed"`!), `badge = "Стенд ⏳"`, `badge_tone = "attention"`.
      - When `auto_merge` was `rejected` with a `transient_infra` error (and `stage_verify` passed, circuit breaker not tripped), set `merge_status = "retrying"`, `badge = "Ждёт автомерджа"`, `badge_tone = "attention"`.
  - **UI surfaces (`autofixer/control/web/app.js`, `clients/herdr-mod/main.js`):**
    - Add `"deferred_infra": "Ожидает сервис"` to `STATUS_LABELS` in both Web UI and Herdr mod.
    - Handle `sv.status === "deferred"` (`"Стенд ⏳"`), `mg.status === "retrying"` (`"Автомердж ⏳"`), and `pm.status === "deferred"` (`"Прод ⏳"`) in the 4-step delivery strip in both Web UI and Herdr mod.

## Risks / Trade-offs

- **[Risk] False-classifying a permanent failure as `transient_infra` could loop silently.** → Mitigation: Keep `classify_error` strict and allowlisted to explicit transport/network/HTTP-5xx/429/SSH-255 signals and explicit hook `infra_error=true`; HTTP 400/401/403/404/422, PHP/lint/test failures, conflicts, and policy rejections always classify as `permanent`.
- **[Risk] Supervisor Step 2b auto-merging an old pre-existing PR that was never meant to auto-merge.** → Mitigation: Step 2b ONLY retries runs that explicitly have a prior `auto_merge` `rejected` event with a `transient_infra` error (or just had missing PRs backfilled in Step 2a), STILL passes through full `evaluate_auto_merge_eligibility` (including `stage_verify` confirmed + circuit breaker not tripped + `require_human_merge_paths` + conflict-free `git merge-tree`), and respects `auto_merge` policy.
- **[Risk] Alert fatigue during a 4-hour VPN/service outage.** → Mitigation: Exponential backoff caps at 30 min, and outage alerts are deduplicated per outage key (1 alert when outage starts / persists, cleared on recovery).
- **[Risk] External TH hooks (`~/.config/autofixer/checks/`) live outside this public repository.** → Mitigation: Core automatically classifies SSH `rc=255`, timeouts, and network strings as `infra_error=True` even without hook changes; updating the external TH hooks to emit explicit `"infra_error": true` is an additive hardening step during rollout.
