# Proposal: Plan Review and Merge-Conflict Resolution

## Why

Two gaps still cause avoidable rework and unmergeable PRs in multi-repo agentic workflows:
1. Phase 1 investigation plans are sent straight into Phase 2 code editing without an independent sanity/safety check, so flawed assumptions (e.g., OOM/unbounded reads, wrong scope, or obvious prompt-injection attempts) are only caught after spending edit and verification tokens.
2. When target branches (such as `origin/master` or `origin/main`) advance while a task is running or after a draft PR is opened, the system does not run a merge-conflict check (`git merge-tree`) before opening PRs or monitor already-opened PRs in the supervisor to return conflicted tasks to `TO DO` automatically.

## What Changes

- **Independent Plan Review (`staged-agentic-execution`):**
  - After Phase 1 (`run_agentic_investigate`) succeeds, run an independent read-only plan review using the configured reviewer tier (`models.reviewer` + `reviewer_fallback`) against the task ticket, allowed `edit_paths`, `forbidden_paths`, and `runtime_hint` constraints.
  - Check plan alignment with the ticket, architectural/safety/performance risks, and obvious prompt-injection / policy-violation signals (acknowledging that LLM screening complements, and never replaces, deterministic sandboxing and path/budget invariants).
  - Support three structured verdicts: `approved` (proceed to Phase 2 with any non-blocking cautions attached), `needs_revision` (run one bounded Phase 1 revision with reviewer feedback before editing), and `rejected_policy` (pause immediately in `awaiting_approval` with `kind = "plan_review_rejected"` and a plain-language summary without modifying code).
- **Pre-PR & Post-PR Merge-Conflict Detection and Auto-Rework (`multi-repo-vcs`):**
  - Add an offline, non-mutating Git plumbing conflict checker (`git merge-tree --write-tree`) that verifies whether a candidate commit or published branch merges cleanly into the latest target ref (`origin/<target_branch>`) without touching any working tree.
  - Run a pre-publish conflict check before opening draft PRs: if a target ref advanced with conflicting changes during the run, do not open a broken PR; instead record the conflicting files in attempt history and re-run from the updated base (or finish in rework if attempts are exhausted).
  - Add post-PR conflict monitoring in `SupervisorEngine`: for recently published unmerged runs with `pr_urls`, fetch the target ref and run `git merge-tree`; if a conflict appears (deduplicated per `(run_id, target_sha)`), post a human-readable comment listing the conflicting repo(s)/file(s), transition the tracker card back to `todo` so the worker rebuilds cleanly from the fresh target branch, and notify the operator once.
  - When a new draft PR is opened for a task that already had a prior published run/PR in `state.db`, link the superseded PR context cleanly without force-pushing or auto-merging.

## Capabilities

### New Capabilities
- None (extends existing core capabilities cleanly).

### Modified Capabilities
- `staged-agentic-execution`: Add independent pre-edit plan review with one bounded revision cycle and policy/injection pause gate.
- `multi-repo-vcs`: Add non-mutating `git merge-tree` conflict detection before draft PR publication and automated supervisor conflict detection returning conflicted PR tasks to `todo`.

## Impact

- `autofixer/workflows/reviewer.py`: `PLAN_REVIEW_SCHEMA`, `PlanReviewVerdict`, `IndependentReviewer.review_plan(...)`.
- `autofixer/workflows/stages.py`: optional `plan_feedback` input to `run_agentic_investigate(...)`.
- `autofixer/workflows/engine.py`: Phase 1 -> `plan_review` -> optional 1 revision -> Phase 2 flow; pre-publish merge-conflict check against refreshed target ref before `open_draft_pr`.
- `autofixer/core/summary.py`: plain-language Russian approval formatter for `kind = "plan_review_rejected"`.
- `autofixer/vcs/publish.py`: `check_merge_conflicts(repo_cfg, target_ref, commit_or_branch)` using `git merge-tree --write-tree` and `is_branch_merged(...)`.
- `autofixer/workflows/supervisor.py`: deduplicated post-PR conflict watchdog returning conflicted unmerged PR tasks to `todo` with tracker comment and operator notification.
- `tests/workflows/test_bugfix_engine.py`, `tests/vcs/test_multi_repo_vcs.py`, `tests/workflows/test_supervisor.py`: regression tests for plan review verdicts/revisions/policy pause and pre-/post-PR conflict detection.

## Out of Scope / Deferred

- Auto-merging into production branches (`master`/`main`) remains strictly prohibited.
- Automated staging-server deployment (`develop` merge + test-stand smoke run) is deferred to a separate change so this change stays focused and verifiable.
