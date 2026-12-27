# Tasks

## 1. Echelon 1 — Independent Plan Review Before Code Edits

- [x] 1.1 Add `PLAN_REVIEW_SCHEMA`, `PlanReviewVerdict`, and `IndependentReviewer.review_plan(...)` in `autofixer/workflows/reviewer.py`, plus `plan_feedback` support in `StageRunner.run_agentic_investigate(...)` (`autofixer/workflows/stages.py`) and Russian summary formatting for `plan_review_rejected` in `autofixer/core/summary.py`. Verify with `mypy --ignore-missing-imports autofixer`.
- [x] 1.2 Wire pre-edit plan review into `WorkflowEngine.run_bugfix(...)` (`autofixer/workflows/engine.py`): handle `approved` (attach cautions), `needs_revision` (1 bounded Phase 1 revision + re-review), `rejected_policy` (pause in `awaiting_approval` with `kind = "plan_review_rejected"`), and transient provider degradation. Add unit tests in `tests/workflows/test_bugfix_engine.py` covering all three verdicts and verify via Docker `bash check.sh unit`.

## 2. Echelon 2 — Non-Mutating Pre-PR and Post-PR Merge-Conflict Detection

- [x] 2.1 Implement `MergeConflictCheck`, `check_merge_conflicts(...)`, and `check_patch_merge_conflicts(...)` in `autofixer/vcs/publish.py` using `git merge-tree --write-tree --name-only` and `git merge-base --is-ancestor` (zero working-tree mutation). Add unit tests in `tests/vcs/test_multi_repo_vcs.py` covering clean merge, conflicting merge file extraction, and already-merged branches, and verify via Docker `bash check.sh unit`.
- [x] 2.2 Add the pre-publish conflict gate in `WorkflowEngine.run_bugfix(...)` before opening draft PRs (recording conflicting files into `history` and `conflict:rejected` instead of opening an unmergeable PR) and add the deduplicated post-PR conflict watchdog in `SupervisorEngine.sweep(...)` (`autofixer/workflows/supervisor.py`) that comments on the tracker card, transitions conflicted unmerged tasks back to `todo`, and notifies the operator once. Add unit tests in `tests/workflows/test_supervisor.py` and `tests/workflows/test_bugfix_engine.py`, and verify via Docker `bash check.sh unit`.

## 3. Echelon 3 — Full Verification

- [x] 3.1 Run `mypy --ignore-missing-imports autofixer` and full Docker verification (`bash check.sh all`, including `test_repo_hygiene.py`), confirming 0 errors and all tests green.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive plan-review-and-conflict-resolution --yes` once all tasks and `bash check.sh all` pass.
