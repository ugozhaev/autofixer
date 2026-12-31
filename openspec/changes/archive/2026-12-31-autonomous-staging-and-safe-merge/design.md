# Design: Autonomous Staging Verification & Safe Auto-Merge

## Goals & Non-Goals

**Goals:**
1. Maximize reliable autonomous merges (~80–90% of routine fixes) without requiring humans to manually read routine PRs.
2. Enforce a two-tier safety boundary:
   - Hard exclusion of forbidden domains (e.g., billing/payments) before any edit is attempted.
   - Human-merge blacklist for truly high-risk changes (migrations/schema changes, deployment/CI configs, configured sensitive paths such as tariffs/limits/auth).
3. Keep the Autofixer core small, generic, and domain-free by delegating staging deployment/testing and post-merge production log checks to simple external commands configured in trusted profiles (`JSON on stdin -> JSON on stdout`).
4. Close the production feedback loop with automatic revert PR creation and an auto-merge circuit breaker on post-merge regression.
5. Eliminate worker poll-cycle crashes caused by transient classifier provider timeouts.

**Non-Goals:**
- No in-core Playwright/browser runner or project-specific SSH/ClickHouse logic inside this public repository.
- No feature-flag frameworks in target repositories.
- No shared `develop`/`staging` git aggregation branch (staging verifies isolated `base + 1 PR` per run to avoid branch poisoning).
- No new task lifecycle stages beyond the existing 9 internal stages.

## Architecture & Data Flow

```text
[Worker poll cycle (cli.py)]
  - Shared-board classify wrapped in try/except -> skips failing candidate, never crashes cycle
  - Forbidden topic pre-check -> excludes forbidden domains before claiming/editing

[WorkflowEngine.execute() (workflows/engine.py)]
  work -> verify (offline candidate) -> review (independent LLM) -> publish (PR -> base)
                                                                       |
                                                    (1) stage_verify_cmd (optional, external)
                                                        stdin: JSON {project_id, task_key, branch, pr_urls, files}
                                                        stdout: JSON {ok, summary, details}
                                                                       |
                                            +--------------------------+--------------------------+
                                            | fail                                                | pass (or not configured)
                                            v                                                     v
                                  log stage_verify=rejected                       evaluate_auto_merge_eligibility()
                                  leave published / retry fix                     (vcs/merge.py: pure deterministic gate)
                                                                                                  |
                                                                      +---------------------------+---------------------------+
                                                                      | eligible=False                                        | eligible=True
                                                                      | (blacklist / migrations / circuit breaker / mode=off) | (mode=safe|all)
                                                                      v                                                       v
                                                            remain published                                     execute_run_merge_chain()
                                                            notify operator (with reason)                        status=merged, internal=done
                                                                                                                 quiet notification (if enabled)

[SupervisorEngine.sweep() (workflows/supervisor.py)]
  - Scans recent merged runs where post_merge_check_cmd is configured
  - At each configured window in post_merge_check_delays_min (e.g. 15, 60 min), deduplicated via SQLite flag:
      executes post_merge_check_cmd (stdin: JSON {project_id, task_key, run_id, branch, commits, pr_urls, files, merged_at, window_min})
      - ok=true  -> emit post_merge_check=confirmed (feeds project trust stats)
      - ok=false -> set flag auto_merge_paused:<project_id> (circuit breaker)
                    + if auto_revert_on_post_merge_failure: create revert branch & PR (best-effort)
                    + send high-priority operator alert with failure summary & revert PR URL
```

## Module Contracts

### 1. `autofixer/core/models.py` & `autofixer/core/profiles.py`
Extend `AutoMergeMode = Literal["off", "safe", "all"]` and `AutonomyPolicy`:
- `auto_merge: AutoMergeMode = "off"`
- `require_human_merge_paths: tuple[str, ...] = ()`
- `forbidden_topics: tuple[str, ...] = ()`
- `stage_verify_cmd: str = ""`
- `stage_verify_timeout_s: int = 300`
- `post_merge_check_cmd: str = ""`
- `post_merge_check_delays_min: tuple[int, ...] = (15, 60)`
- `auto_revert_on_post_merge_failure: bool = True`
- `quiet_auto_merge_notifications: bool = False`
- `report_language: str = ""`

Validation rules in `profiles.py`:
- `auto_merge` must be in `{"off", "safe", "all"}`.
- `forbidden_topics` normalized to lowercase non-empty strings.
- `stage_verify_timeout_s` must be positive int (<= 1800).
- `post_merge_check_delays_min` must be a non-empty list of positive ints (sorted & deduplicated).
- `require_human_merge_paths` validated via `_check_glob_list(..., allow_empty=True)`.

### 2. `autofixer/vcs/merge.py`
Add built-in structural high-risk globs applied in `auto_merge = "safe"` mode:
```python
DEFAULT_HIGH_RISK_MERGE_PATTERNS: tuple[str, ...] = (
    "**/migrations/**",
    "**/migration/**",
    "**/*migration*.sql",
    "**/*.sql",
    ".drone.yml",
    "**/.drone.yml",
    ".github/workflows/**",
    "docker-compose*.yml",
    "docker-compose*.yaml",
    "**/Dockerfile*",
    "**/deploy/**",
    "**/*.service",
    "**/*.timer",
)
```
Extend `AutoMergeDecision`:
- `eligible: bool`
- `reason: str`
- `matched_paths: tuple[str, ...] = ()`
- `prod_files_count: int = 0`
- `test_files_count: int = 0`

Extend `evaluate_auto_merge_eligibility(...)`:
- New optional parameters: `staging_passed: bool = True`, `circuit_breaker_tripped: bool = False`.
- Checks in strict fail-closed order:
  1. `mode == "off"` -> ineligible.
  2. `circuit_breaker_tripped` -> ineligible (`"auto-merge circuit breaker is paused after post-merge failure"`).
  3. `not pr_urls` / `not verify_passed` / `not review_approved` / `not staging_passed` -> ineligible.
  4. `FROZEN_SAFETY_PATTERNS` (in `self_repair` mode) -> ineligible.
  5. `profile.autonomy.require_human_merge_paths` -> ineligible (matches in both `"safe"` and `"all"`).
  6. `DEFAULT_HIGH_RISK_MERGE_PATTERNS` (when `mode == "safe"`) -> ineligible (migrations / deploy / infra configs require human merge).
  7. Otherwise -> `eligible=True`.

Add `create_revert_pr_chain(profile, *, run, hosting_factory) -> dict[str, Any]`:
- For each repo in reverse `merge_order`, fetches base branch, creates a clean revert commit via Git worktree (`git revert --no-edit <sha>` or patch reverse) on branch `revert/<task_key>-<short_run_id>`, pushes, and opens a revert PR via `hosting_factory`. Never force-pushes or mutates user working trees; errors are captured cleanly in the returned dict.

### 3. External Hook Runner (`autofixer/workflows/hooks.py`)
Small focused helper (~80 lines) shared by `engine.py` and `supervisor.py`:
- `run_external_check_hook(cmd: str, payload: dict[str, Any], *, timeout_s: int, cwd: Path | None = None) -> ExternalHookResult(ok, summary, details, returncode, timed_out)`
- Invokes `subprocess.run(["bash", "-lc", cmd], input=json.dumps(payload), capture_output=True, text=True, timeout=timeout_s)`.
- Parses last valid JSON object from stdout (`{"ok": ..., "summary": ..., "details": ...}`); if stdout is not valid JSON, falls back to `ok = (returncode == 0)` with redacted stdout/stderr tail.
- Strictly redacts stdout/stderr via `redact_text` before persisting to events or notifications.

### 4. `autofixer/workflows/engine.py`
- **Forbidden-topic pre-check:** right before editing (and during triage prompt), check `profile.autonomy.forbidden_topics` against task title + description. If matched, set `internal_tasks.stage = "deferred"` and `runs.status = "deferred"` with summary explaining excluded domain (no edits, no PR).
- **Pre-merge staging hook:** in `_finalize_published_run`, if `profile.autonomy.stage_verify_cmd` is configured and `pr_urls` is non-empty, call `run_external_check_hook(...)` and emit `stage_verify` (`confirmed` / `rejected`). Pass `staging_passed=hook_res.ok` and `circuit_breaker_tripped=bool(self.store.get_flag(f"auto_merge_paused:{profile.id}"))` into `evaluate_auto_merge_eligibility`.

### 5. `autofixer/workflows/supervisor.py` & Control API (`autofixer/control/service.py`)
- **Post-merge production checks:** in `SupervisorEngine.sweep()`, iterate recent `merged` runs (e.g., last 7 days) for profiles with `post_merge_check_cmd`. For each delay window `w` in `post_merge_check_delays_min`, once `elapsed_min >= w` and flag `supervisor:post_merge:{run_id}:{w}` is unset:
  - Execute `run_external_check_hook(post_merge_check_cmd, payload, timeout_s=...)`.
  - Set dedup flag `supervisor:post_merge:{run_id}:{w}` = `"ok"` or `"fail"`.
  - Emit `post_merge_check` event (`confirmed` or `rejected`).
  - On failure: set `auto_merge_paused:{project_id}` = reason, run `create_revert_pr_chain` if `auto_revert_on_post_merge_failure` is True, and send immediate Telegram alert.
- **Quiet notifications:** when `quiet_auto_merge_notifications` is True, `SupervisorEngine` continues sending `[Autofixer · На мердж]` only for `published` PRs (which by definition were NOT auto-merged, e.g., hit human blacklist or failed staging) and includes the blacklist/staging reason when present in the latest `auto_merge` / `stage_verify` event.
- **Control API:** expose `auto_merge_paused` status and `post_merge_stats` (`passed`, `failed`) per project in `get_project_detail` / `get_statistics`, plus a simple `POST /api/v1/projects/{id}/autonomy/resume-auto-merge` (or reuse `resume`) endpoint to clear the circuit breaker after an incident.

### 6. `autofixer/cli.py`
- Wrap `classifier.classify(candidate, board_profiles, ...)` in `try/except Exception as exc`: emit `classify` rejected event (`redact_text(str(exc))`), log to stderr, and `continue` to the next candidate instead of crashing the worker process.

## Security & Hygiene Invariants
- External commands (`stage_verify_cmd`, `post_merge_check_cmd`) come **strictly** from operator-owned external profiles, never from target repositories.
- Zero internal hostnames, credentials, or domain-specific scripts are placed in this repository.
- Revert operations always create a new `revert/...` branch and PR (never `git push --force`).
- All hook outputs are redacted before storage in SQLite or delivery to Telegram.
