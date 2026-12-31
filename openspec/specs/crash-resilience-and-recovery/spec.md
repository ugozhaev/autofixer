# crash-resilience-and-recovery Specification

## Purpose

Ensures autonomous tasks recover cleanly after host reboots, unexpected worker exits, interrupted publications, and low-disk-space conditions without manual database edits or silent infinite retry loops.

## Requirements

### Requirement: Bounded board requeue for crashed worker runs
When the supervisor detects an in-flight run (`running`, `in_progress`, `in_review`, or `fixing`) whose worker lease is absent past the grace window, it SHALL mark the run `failed` and inspect the tracker card. If the card is still in an active working column, the supervisor SHALL return it to the queue up to a bounded limit per task version (default 2) while preserving the task workspace, or escalate to `needs_attention` with an alert once the limit is reached.

#### Scenario: Crashed run is automatically returned to the queue
- **WHEN** a worker process exits unexpectedly while a task card is in an active working column and no live process holds the task lease past the grace window
- **THEN** the supervisor marks the run `failed`, transitions the card back to the queue column via the durable tracker outbox, posts a short recovery comment, and preserves the persistent task workspace on disk

#### Scenario: Repeated crashes escalate to needs attention instead of looping forever
- **WHEN** the same task version has already been automatically requeued for crashes up to the configured crash-requeue limit and crashes again
- **THEN** the supervisor moves the card to `needs_attention` (or configured rework column), posts a summary explaining repeated crashes, and emits a deduplicated operator alert

#### Scenario: Manually moved card is not overwritten by crash recovery
- **WHEN** a run died without holding a lease, but a human has already moved the tracker card to `done`, `deferred`, `ready_to_merge`, or the queue column
- **THEN** the supervisor marks the run `failed` in local state without overriding the card's board column

### Requirement: Atomic lease metadata and crash-safe persistence
Task lease metadata files SHALL be written atomically via temp-file fsync and rename, and temporary files created during atomic JSON writes SHALL be removed if writing fails (such as on `ENOSPC`). Acquiring a fresh task lease without a `previous` epoch SHALL tolerate a truncated or corrupted `.lease.json` metadata file rather than failing permanently.

#### Scenario: Corrupted lease metadata does not permanently wedge a task
- **WHEN** an existing `.lease.json` file is empty or contains truncated JSON after an abrupt power loss or disk-full error
- **THEN** acquiring a fresh lease succeeds, rewrites valid metadata atomically, and `owned()` returns `false` on malformed metadata instead of raising a JSON parse error

#### Scenario: Failed atomic JSON write cleans up its temporary file
- **WHEN** persisting a receipt or lease metadata file fails mid-write due to an `OSError`
- **THEN** no orphaned temporary file is left behind in the target directory

### Requirement: Fail-closed low-disk-space guardrail and alerting
Before claiming new tasks or resuming paused sessions, the worker SHALL verify free disk space on the state directory and system temp directory against a configurable minimum threshold (default 1024 MB / 512 MB). The supervisor SHALL monitor free disk space, run safe cleanup of eligible stale workspaces and temp directories when low, report disk status in service health, and alert operators even if SQLite writes fail.

#### Scenario: Worker refuses to claim tasks when disk space is below threshold
- **WHEN** free disk space on the state directory or temporary directory drops below the configured threshold
- **THEN** the worker skips claiming new tasks, logs a clear low-disk warning, and exits cleanly without mutating tracker cards

#### Scenario: Supervisor runs safe cleanup and alerts when disk space is low
- **WHEN** a supervisor sweep detects low free disk space on the state directory or temporary directory
- **THEN** it cleans up completed or expired task workspaces and stale temporary directories, and emits an operator alert if free space remains below threshold even when SQLite writes fail with `OperationalError`

### Requirement: Cleanup of orphaned containers, temp directories, and stale Git worktrees
Spawned `author` and `candidate` Docker containers SHALL carry a run-identifying label (`autofixer.run_id`). When the supervisor recovers a dead run whose lease is confirmed absent past the grace window, it SHALL issue a best-effort removal of any lingering containers carrying that `run_id` label, and during sweeps SHALL prune stale Git worktree metadata and expired orphaned temporary directories when no live worker holds a lease.

#### Scenario: Dead run terminates its orphaned container
- **WHEN** the supervisor recovers a stale run whose worker lease is no longer held
- **THEN** it performs a best-effort lookup and forced removal of Docker containers labeled with that exact dead `run_id` without affecting containers of live runs

#### Scenario: Stale Git worktrees and orphaned temp dirs are pruned safely
- **WHEN** the supervisor runs with no active task leases held
- **THEN** it removes expired `autofixer-*` temporary directories older than the orphan TTL and runs `git worktree prune` on configured repositories

### Requirement: Resilient shared-board classification during worker poll cycles
When classifying an unbound task on a shared board in the worker poll cycle, transient provider, container, or network errors (such as HTTP timeouts or non-zero author container exits) SHALL NOT crash the worker process or prevent processing of subsequent already-bound tasks in the queue.

#### Scenario: Transient classifier timeout skips only the failing candidate
- **WHEN** `classifier.classify()` raises `OSError` or `TimeoutError` for one unbound candidate on a shared board while another already-bound task is runnable in the queue
- **THEN** the worker records a warning/rejected `classify` event for the failing candidate, leaves its internal stage unchanged for retry on a future cycle, and continues processing the next runnable candidate without exiting non-zero

### Requirement: Unified transient infrastructure vs permanent error classification
The system SHALL classify external dependency failures into `transient_infra` (timeouts, DNS/socket/VPN errors, HTTP 429/502/503/504, SSH exit code 255, LLM quota/capacity/overloaded/empty author-container exits after fallback exhaustion, or explicit hook `infra_error=true`), `auth_expired` (provider authentication/login/token expiry across all fallback tiers), or `permanent` (code/test failures, merge conflicts, policy rejections, or 4xx client validation errors).

#### Scenario: Network timeout or SSH transport failure classifies as transient infrastructure
- **WHEN** an external API call raises a socket/URL timeout, HTTP 503, or an external hook exits with SSH transport code 255 or returns `{"ok": false, "infra_error": true}`
- **THEN** the classifier returns `transient_infra`

#### Scenario: LLM provider outage or auth expiry is distinguished from code failure
- **WHEN** all configured LLM fallback tiers fail with `quota exceeded`, `overloaded`, or `agy exited with status 1:` (transient), OR with `unauthorized` / `token expired` / `login required` (`auth_expired`)
- **THEN** the classifier returns `transient_infra` or `auth_expired` respectively rather than `permanent`

#### Scenario: Code verification failure or HTTP 400 classifies as permanent
- **WHEN** a verification hook returns `{"ok": false, "summary": "unit test failed"}` without `infra_error=true`, or a hosting API returns HTTP 400/404/422
- **THEN** the classifier returns `permanent`

### Requirement: Bounded in-process retry and idempotent PR creation for hosting providers
PR hosting providers (Bitbucket, Forgejo, GitHub) and `push_branch_for_pr` SHALL retry `transient_infra` errors in-process with short exponential backoff (up to 3 attempts), and `open_draft_pr` SHALL reuse an existing open PR for the same `(source, target)` branch instead of failing or creating duplicates.

#### Scenario: Transient hosting timeout succeeds on in-process retry
- **WHEN** a hosting API call fails once with `URLError(timed out)` or HTTP 503 and succeeds on the next attempt
- **THEN** the provider retries automatically after backoff and returns the successful response without failing the workflow

#### Scenario: Client validation error is not retried
- **WHEN** a hosting API call fails with HTTP 400 or HTTP 403
- **THEN** the provider fails immediately on attempt 1 without retrying

#### Scenario: Retried open_draft_pr reuses an already-created PR
- **WHEN** `open_draft_pr` is retried after an earlier timeout and an open PR for the same source and target branch already exists on the hosting server
- **THEN** `open_draft_pr` returns the existing PR URL without creating a duplicate PR

### Requirement: Graceful multi-hour VPN and external service deferral in worker and engine
On `VpnPreflightError`, the worker SHALL exit cleanly (code 0) with a deduplicated alert instead of crashing. On in-run `transient_infra` errors (Git fetch, LLM/VPN, or `stage_verify_cmd`), the engine SHALL preserve workspace edits and `task_context`, mark the run `deferred_infra`, keep `internal_tasks.stage = "ready"`, and apply exponential backoff (`2m -> 5m -> 15m -> 30m` cap) without burning attempts or quarantining.

#### Scenario: VPN preflight failure exits cleanly and resumes automatically after recovery
- **WHEN** `AuthorExecutor.preflight()` fails with `VpnPreflightError` during a worker poll cycle
- **THEN** the worker skips claiming tasks, emits a deduplicated outage alert, exits with code 0, and automatically resumes normal claiming on the first poll cycle after VPN recovers

#### Scenario: Prolonged outage during task execution defers without burning attempts or losing edits
- **WHEN** a task run encounters `transient_infra` during workspace setup, an LLM call, or `stage_verify_cmd`
- **THEN** the engine preserves any saved edits and `task_context`, marks the run `deferred_infra`, leaves `internal_tasks.stage = "ready"`, sets an exponential `infra_backoff:<project_id>:<task_key>` timestamp (capped at 30 minutes), does NOT consume code-fix retries or quarantine the task, and the worker skips the task until the backoff window expires

#### Scenario: Task resumes and completes automatically after a multi-hour outage
- **WHEN** a `deferred_infra` task's backoff expires after a 3-hour outage and the external service is reachable again
- **THEN** the worker clears the backoff state on successful execution, resumes from the preserved `task_context`, and completes the task normally

#### Scenario: Exhausted LLM providers trigger global LLM backoff while delivery continues independently
- **WHEN** an in-run LLM call exhausts all configured fallback tiers due to `transient_infra` or `auth_expired`
- **THEN** the system records global `infra_backoff:llm` (`2m -> 5m -> 15m -> 30m`, with an immediate operator alert on `auth_expired`), the worker skips claiming new LLM tasks across all projects until the backoff expires, and the supervisor continues pushing PRs, running safe auto-merges, and executing post-merge prod checks independently of LLM availability

### Requirement: Durable multi-hour delivery completion in supervisor
During each sweep, the supervisor SHALL automatically finish incomplete PR pushes/creations, transient-failed safe auto-merges, and failed auto-revert PR creations with per-run exponential backoff once Git/hosting services recover, even hours after the initial run ended.

#### Scenario: PR that failed auto-merge on Bitbucket timeout is automatically merged by supervisor
- **WHEN** a `published` run passed `stage_verify`, has an open PR, satisfies `auto_merge = "safe"`, and its latest `auto_merge` event was rejected due to `<urlopen error timed out>`
- **THEN** a subsequent supervisor sweep once the hosting API is reachable automatically merges the PR, marks the run `merged`, sets `internal_tasks.stage = "done"`, transitions the board card to `DONE`, and emits `pr_merged`

#### Scenario: Locally published branch without PRs is pushed and opened once Git/hosting recovers
- **WHEN** a `published` run has local commits on its repair branch, a configured `draft_pr` repo has no entry in `pr_urls_json`, and the Git remote / hosting API was down for 2 hours
- **THEN** once connectivity returns, the supervisor pushes the branch, opens the PR (idempotently), updates `runs.pr_urls_json`, and proceeds to pending safe auto-merge if eligible

#### Scenario: Pending revert PR is retried until hosting API recovers
- **WHEN** a genuine post-merge production regression triggers auto-revert while the hosting API is down
- **THEN** the supervisor persists `pending_revert:<run_id>` in SQLite, keeps `auto_merge_paused:<project_id>` active, and creates the revert PR automatically on a later sweep once the hosting API recovers
