# Proposal

## Why

Autonomous fixes currently stall at the merge stage (`auto_merge = "off"` by default), leaving dozens of verified PRs waiting for manual review while branches drift into merge conflicts. At the same time, transient classifier timeouts can abort an entire worker poll cycle before already-bound tasks are processed, and merged PRs receive no automated post-deploy verification or rollback protection. To maximize reliable autonomous merges (~80–90% of routine fixes) without requiring humans to read every PR or adding complex in-core orchestration, Autofixer needs a deterministic risk/exclusion gate, an external staging-verification hook before merge, and an external post-merge production check with automatic revert and circuit breaker.

## What Changes

- **Two-tier risk & exclusion policy in `[autonomy]` (`models.py`, `profiles.py`, `merge.py`, `stages.py`):**
  - **Hard exclusion (`forbidden_topics` / existing `RepoConfig.forbidden_paths`):** tasks matching operator-forbidden domains (e.g., billing, payments) are rejected/deferred on intake/triage and never edited or merged.
  - **Human-merge blacklist (`require_human_merge_paths` + built-in structural guards):** PRs touching migrations/schema changes, deployment/CI configs, or configured sensitive paths (e.g., tariffs, limits, auth/permissions) are always routed to human merge approval; all other verified PRs are eligible for autonomous merge under `auto_merge = "safe"` (or `"all"`).
- **External pre-merge staging verification hook (`autonomy.stage_verify_cmd`):**
  - Optional project-profile command invoked after offline `verify` + independent `review` + PR publication (before auto-merge). Receives JSON context (`project_id`, `task_key`, `branch`, `repos`, `pr_urls`, `files`) on stdin and returns JSON (`{"ok": bool, "summary": str, "details": str}`).
  - Passing staging verification unlocks autonomous merge for non-sensitive PRs; failing staging verification rejects the merge and returns actionable staging logs for a fix retry (or `needs_attention` if retries are exhausted) without touching the target branch.
- **External post-merge production verification, trust counter, and automatic revert (`autonomy.post_merge_check_cmd` + `supervisor.py`):**
  - Optional project-profile command executed by `SupervisorEngine.sweep()` at configured intervals after merge (e.g., 15 and 60 minutes) with merged run metadata.
  - `ok: true` records a confirmed `post_merge_check` event feeding a per-project reliability counter in statistics/UI.
  - `ok: false` triggers a fail-safe circuit breaker: automatically pauses `auto_merge` for the project (via SQLite flag), opens a revert PR (or attempts clean revert on the target branch per policy), and sends a high-priority operator alert.
- **Quiet notification mode for autonomous merges (`autonomy.quiet_auto_merge_notifications`):**
  - Suppresses verbose per-PR notifications when a PR is merged autonomously; alerts the operator only when human merge approval is required (sensitive paths / migrations) or when a post-merge check fails / reverts.
- **Worker poll-cycle resilience (`cli.py`):**
  - Guard `classifier.classify()` calls against transient provider/network errors (timeouts, container failures) so one failed classification logs an event and skips only that unclassified task rather than crashing the entire worker cycle.

## Capabilities

### New Capabilities
- `autonomous-staging-and-safe-merge`: Deterministic pre-merge risk/blacklist gate, external pre-merge staging verification hook, post-merge production verification with trust metrics, automatic revert + circuit breaker, and quiet notifications for autonomous merges.

### Modified Capabilities
- `project-profiles`: Extend `[autonomy]` schema with `auto_merge = "safe"`, `forbidden_topics`, `stage_verify_cmd`, `stage_verify_timeout_s`, `post_merge_check_cmd`, `post_merge_check_delays_min`, `auto_revert_on_post_merge_failure`, and `quiet_auto_merge_notifications`.
- `crash-resilience-and-recovery`: Guard shared-board task classification in the worker poll cycle so transient provider timeouts do not abort the worker process or block already-bound tasks.

## Impact

- **Core code:** `autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/vcs/merge.py`, `autofixer/workflows/engine.py`, `autofixer/workflows/stages.py`, `autofixer/workflows/supervisor.py`, `autofixer/cli.py`, `autofixer/control/service.py`.
- **External operator artifacts (outside this repository):** project-specific staging/prod verification scripts and `[autonomy]` / `forbidden_paths` / `require_human_merge_paths` profile entries in `~/.config/autofixer/`.
- **Backward compatibility:** All new `[autonomy]` fields are optional with safe defaults (`auto_merge = "off"`, hooks empty); existing profiles continue to work unchanged.
- **Out of scope / deferred:** In-core browser/Playwright orchestration, feature-flag frameworks in target repositories, and multi-PR shared `develop` branch aggregation (staging verifies isolated `base + 1 PR` per run).
