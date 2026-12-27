# Design: Plan Review and Merge-Conflict Resolution

## Context

See `proposal.md` for motivation. Currently:
- `WorkflowEngine` runs Phase 1 (`StageRunner.run_agentic_investigate`) and immediately feeds the resulting plan into Phase 2 (`StageRunner.run_agentic_edit`). Only after editing and offline verification does `IndependentReviewer.review` inspect the diff.
- `open_multi_repo_workspace` fetches remote base refs (e.g., `origin/master`) at task start, and `check_repo_clean` checks local base drift before `publish_multi_repo`, but neither `WorkflowEngine` nor `SupervisorEngine` runs a 3-way merge conflict simulation (`git merge-tree`) against the latest remote target branch before or after PR creation.

## Goals / Non-Goals

**Goals:**
- Catch flawed architectural assumptions, out-of-scope plans, and obvious prompt-injection attempts cheaply via an independent text-only `plan_review` stage immediately after Phase 1.
- Prevent opening unmergeable draft PRs when a target branch advances mid-run, using Git's built-in non-mutating `git merge-tree --write-tree`.
- Detect post-PR merge conflicts in `SupervisorEngine` and automatically return unmerged conflicted tasks to `todo` with exact conflicting file paths, deduplicated per `(run_id, target_sha)`.

**Non-Goals:**
- Relying on LLM plan review as the sole security boundary (deterministic `edit_paths`, secret scanning, `network_mode: none`, token/cost budgets, and manual PR merge remain primary invariants).
- Auto-merging or force-pushing any remote branch.
- Auto-deploying to staging or production servers (deferred).

## Decisions

### 1. Lightweight independent `plan_review` contract (`autofixer/workflows/reviewer.py`)
- Add `PLAN_REVIEW_SCHEMA` with fields: `context` (SHA-256 digest echo), `verdict` (`"approved" | "needs_revision" | "rejected_policy"`), `summary` (plain-language Russian/configured-language verdict), `findings` (list of concrete technical/scope/risk items), and `policy_flags` (list of explicit injection/policy concerns if any).
- Add `PlanReviewVerdict` dataclass and `IndependentReviewer.review_plan(profile=..., run_id=..., task=..., investigation=...)`.
- Run `review_plan` as a **fast text-only call** (no workspace container mount needed) on `router.select_reviewer_tiers(profile.models)`.
  - *Rationale:* A text-only review of the compact Phase 1 plan + ticket + repo constraints takes ~5–15 seconds and minimal tokens, avoiding doubling Phase 1 latency while still using the independent strong reviewer tier (`models.reviewer` + `reviewer_fallback`).
  - *Alternative considered:* Full agentic read-only plan review mounting `/workspace` — rejected because it adds 2–4 minutes per task and duplicates Phase 1 exploration; full agentic review still runs after code edits.

### 2. Bounded revision loop and policy pause (`autofixer/workflows/engine.py`, `stages.py`, `core/summary.py`)
- Add optional `plan_feedback: list[str] | None = None` to `StageRunner.run_agentic_investigate(...)`.
- In `WorkflowEngine.run_bugfix(...)`, after Phase 1 returns `phase1_investigation`:
  - Call `self.reviewer.review_plan(...)`, accumulating tokens/cost and emitting `stage="plan_review"`.
  - If `verdict == "needs_revision"`: run at most **1** revision call to `run_agentic_investigate(..., plan_feedback=list(pr.findings))`, emit updated `plan`, and re-run `review_plan`. If still `needs_revision`, proceed to Phase 2 with the reviewer's findings attached as `plan_review_notes` so the editor addresses them directly (avoiding infinite plan loops).
  - If `verdict == "rejected_policy"`: create a pending approval (`kind="plan_review_rejected"`) with payload containing `task_key`, `task_title`, `summary`, `findings`, `policy_flags`, and `plan`; mark run `awaiting_approval`; return immediately without editing code. Add a plain-language Russian formatter for `plan_review_rejected` in `autofixer/core/summary.py`.
  - If all reviewer tiers fail transiently during `review_plan`: emit `plan_review:rejected` with redacted errors and degrade gracefully to Phase 2 (never crashing the worker).

### 3. Non-mutating Git conflict check via `git merge-tree --write-tree` (`autofixer/vcs/publish.py`)
- Add `check_merge_conflicts(repo_cfg: RepoConfig, commit_or_ref: str, *, fetch: bool = True) -> MergeConflictCheck`:
  - Resolve target ref: if `repo_cfg.delivery.target_branch` is set and a remote (`repo_cfg.delivery.remote or "origin"`) exists, target is `refs/remotes/<remote>/<target_branch>` (best-effort `git fetch <remote> <target_branch>` when `fetch=True`); otherwise fall back to `resolve_base_ref(repo_cfg.base)`.
  - Check `is_merged` via `git merge-base --is-ancestor <commit_or_ref> <target_ref>` (return clean + `already_merged=True` when rc=0).
  - Run `git merge-tree --write-tree --name-only <target_ref> <commit_or_ref>` (available since Git 2.38; current host/Docker Git >= 2.39).
  - Exit code `0` -> clean merge (`has_conflicts=False`); exit code `1` -> parse conflicting file paths from stdout lines after the tree OID (`has_conflicts=True`, `conflicting_files=(...)`).
  - Never touches the repository's working tree, index, or `HEAD`.
  - *Fallback:* if `git merge-tree --write-tree` is unavailable on an older Git binary (rc=129), fail-open with a logged warning rather than breaking publication.

### 4. Pre-PR conflict gate & Post-PR Supervisor watchdog (`engine.py`, `supervisor.py`)
- **Pre-PR gate (`WorkflowEngine`):** right before `publish_multi_repo` when any modified repo has `delivery.mode == "draft_pr"` (or remote base ref): prepare/verify against latest target ref using `check_merge_conflicts` on a temporary prepared commit or after Phase 1 commit creation (before `update-ref`!). Actually, even cleaner: run `check_merge_conflicts` right after `_prepare_repo_commit` / before `update-ref` (or via a helper `check_patch_merge_conflicts(profile, ws.bases, patch)` that builds an ephemeral tree/commit with `commit-tree` and runs `git merge-tree --write-tree <target_ref> <temp_commit>` with zero ref mutations!). If any repo reports conflicts:
  - Emit `stage="conflict", state="rejected"` with `{repo: conflicting_files}`.
  - Append conflicting repos/files to `history` so the next attempt (or next rework cycle) knows what conflicted, and skip opening a broken PR.
- **Post-PR watchdog (`SupervisorEngine.sweep`):**
  - Scan recent `status == "published"` runs (`limit=30`) that have non-empty `pr_urls` and `branch`.
  - Group by `(project_id, task_key)` and inspect only the **latest** published run per task (so older superseded runs never trigger false rework!).
  - For each repo in `pr_urls`: run `check_merge_conflicts(repo_cfg, run["branch"], fetch=apply)`. If all repos are already merged (`already_merged=True`), skip.
  - If any repo has `has_conflicts=True`:
    - Build dedup flag `supervisor:pr_conflict:{run_id}:{target_sha_digest}`.
    - If not already handled: post a clear Russian comment on the tracker card listing the conflicting repo(s) and file(s), transition the card back to `profile.tracker.todo` via `tracker.transition(task, profile.tracker.todo, ...)`, emit `stage="pr_conflict", state="confirmed"`, and send one deduplicated operator notification (`Что случилось / Что сделано / Что будет дальше / Что делать тебе`).

## Risks / Trade-offs

- **False positives in `rejected_policy`** → Mitigated by pausing in `awaiting_approval` (reversible with one click `Approve` in Telegram/Web/Herdr, which resumes the card cleanly) rather than hard-failing or deleting work.
- **Extra latency from `plan_review`** → Mitigated by keeping `review_plan` text-only (no container mount, small prompt) and capping revisions at 1.
- **Older Git versions without `git merge-tree --write-tree`** → Mitigated by checking Git exit code 129 and failing open with a warning; Docker/host Git version verified before implementation.
- **Supervisor fetch latency across many repos** → Mitigated by fetching only the specific repos present in `pr_urls` of the latest published run per task, with bounded timeout (`20s`) and `GIT_SSH_COMMAND="ssh -o BatchMode=yes"`.
