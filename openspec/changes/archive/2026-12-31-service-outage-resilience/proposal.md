# Proposal: End-to-End Service & VPN Outage Resilience

## Why

External dependencies (VPN/proxy, LLM providers, Git remotes, PR hosting APIs such as Bitbucket/Forgejo/GitHub, staging servers, and production log hosts) can become unavailable not just for a few seconds, but for tens of minutes or several hours. Currently, prolonged or transient outages across any stage of the pipeline cause tasks to stall permanently or fail falsely: a single Bitbucket timeout during `auto_merge` leaves a verified PR stuck in `published` (`THP-767`), a Bitbucket/SSH outage during publish leaves a run with empty `pr_urls`, a VPN/SSH outage during `stage_verify_cmd` burns LLM rework attempts on healthy code, an SSH/VPN timeout during `post_merge_check_cmd` falsely trips the circuit breaker and opens bogus revert PRs, and a VPN preflight failure crashes the worker timer loop instead of waiting gracefully.

## What Changes

- **Unified error classification (`transient_infra` vs `permanent`)**: Add a shared classifier (`autofixer/core/resilience.py`) distinguishing network/VPN/proxy/DNS/SSH/5xx/429/timeout infrastructure outages from genuine code, test, conflict, or policy failures, and extend `ExternalHookResult` (`autofixer/workflows/hooks.py`) with an optional `infra_error: bool` flag parsed from hook JSON (`{"ok": false, "infra_error": true}`) as well as automatic transport-error detection.
- **Short in-process retries + idempotent PR creation**: Add bounded transient retries in Bitbucket, Forgejo, and GitHub hosting providers (`_request`) and `push_branch_for_pr`, plus idempotent lookup of existing open PRs on `open_draft_pr` if a previous POST timed out after server-side creation.
- **Graceful VPN/service outage handling in worker & engine (multi-hour tolerance)**:
  - Catch `VpnPreflightError` in `cli.py` cleanly (exit 0, deduplicated outage alert, automatic resume on future timer ticks without crashing).
  - When a workspace git fetch, LLM/VPN call, or `stage_verify_cmd` fails due to `transient_infra`, preserve workspace edits and `task_context`, record `runs.status = "deferred_infra"`, keep `internal_tasks.stage = "ready"` with exponential backoff (`2m -> 5m -> 15m -> 30m` cap, unlimited outage duration — never burning code-fix attempts, never escalating to `needs_attention`, never quarantining).
- **Durable multi-hour completion in `SupervisorEngine.sweep()`**:
  - **Pending PR publication recovery**: Automatically retry pushing local repair branches and opening missing PRs for `published` runs whose `draft_pr` repo has no `pr_url` yet.
  - **Pending safe auto-merge retry**: Automatically retry `execute_run_merge_chain` for `published` runs that passed `stage_verify` (when configured), satisfy `evaluate_auto_merge_eligibility`, and previously failed `auto_merge` due to a transient hosting/network error (or just had missing PRs backfilled).
  - **Non-destructive post-merge deferral & pending revert retry**: When `post_merge_check_cmd` fails with `infra_error=True`, do NOT trip `auto_merge_paused`, do NOT create revert PRs, and do NOT requeue the task; instead record a deferred event with backoff and re-check automatically until the prod host is reachable again (up to 24h). When a genuine prod regression triggers `create_revert_pr_chain` while the hosting API is down, persist a pending revert flag and retry until the revert PR is created.
- **Clear operator visibility**: Map `deferred_infra` to `queued`/`ready` (not `needs_attention`) with `status_reason = "Ожидает сервис / VPN"`, surface deferred staging/merge/prod states in `delivery_status` (Web UI + Herdr), and send deduplicated outage alerts instead of per-tick spam.

## Capabilities

### New Capabilities

<!-- None: all requirements extend existing durable capabilities cleanly. -->

### Modified Capabilities

- `crash-resilience-and-recovery`: Extend crash/outage recovery with unified `transient_infra` vs `permanent` classification, graceful multi-hour VPN/Git/LLM deferral (`deferred_infra` + exponential backoff without burning attempts), short hosting/push retries with idempotent PR creation, and durable supervisor completion for pending PR pushes, pending safe auto-merges, and pending revert PRs.
- `autonomous-staging-and-safe-merge`: Extend `stage_verify_cmd` and `post_merge_check_cmd` hook contracts with `infra_error` distinction so infrastructure outages defer verification instead of triggering LLM code rework, circuit breaker pauses, or false revert PRs; allow supervisor to finish pending safe auto-merges after hosting outages.
- `control-api-and-interfaces`: Surface `deferred_infra` cleanly in queued/ready views with plain Russian `status_reason`, and reflect deferred post-merge checks and pending PR/merge retries in `delivery_status` across Control API, Web UI, and Herdr panel.

## Impact

- **Core Python modules:** `autofixer/core/resilience.py` (new), `autofixer/workflows/hooks.py`, `autofixer/vcs/hosting/{base,bitbucket,forgejo,github}.py`, `autofixer/workflows/engine.py`, `autofixer/workflows/supervisor.py`, `autofixer/cli.py`, `autofixer/core/summary.py`, `autofixer/control/service.py`.
- **UI surfaces:** `autofixer/control/web/app.js`, `clients/herdr-mod/main.js` (minor label/tone support for deferred post-merge & pending PR/merge states).
- **External operator hooks (outside repo):** `~/.config/autofixer/checks/th_stage_verify.py` and `th_post_merge_check.py` will emit `"infra_error": true` on SSH/network/dirty-tree errors (tracked as an external rollout note, zero internal details in public repo).
- **Storage:** Zero new SQLite tables required; reuses `runtime_flags` (backoff & pending-revert keys), `events`, `runs`, `task_context`, and `internal_tasks`.
- **Out of scope / deferred:** Auto-restarting host VPN daemons (Autofixer remains a consumer of host network/VPN, never modifies host networking).
