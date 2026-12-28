# Tasks

## 1. Echelon 1: Remove Sanitization Friction, Self-Inflicted Failures, and Static Model Rigidity

- [x] 1.1 Simplify `validate_source_text` in `autofixer/core/security.py` to reject only binary/null-byte content (no regex credential/PII false positives in source edits) and update unit tests (`bash check.sh unit`).
- [x] 1.2 Extend `AutonomyPolicy` and `ModelPolicy` in `autofixer/core/models.py` and `autofixer/core/profiles.py` with `sanitize_tickets` (default `False`), `skip_intermediate_approvals` (default `True`), `auto_merge` (`off|low_risk|all`, default `off`), `auto_merge_max_files`, `auto_merge_max_lines`, `require_human_merge_paths`, `allow_auto_merge_self_repair`, and simplified `worker`/`fast`/`plan_review` fields with validation and unit tests (`bash check.sh unit`).
- [x] 1.3 Harden `AgyProvider._is_safe_readonly_command` in `autofixer/llm/providers.py` against false-positive rejections on multiline loops, quoted `grep -E`/`awk`/`sed`, and workspace subshells while strictly blocking sensitive system/auth paths (`/run`, `/etc/`, `/proc/`, `/sys/`, `/root`, non-MCP `/tmp/.gemini`) and forbidden binaries (`curl`, `wget`, `ssh`, `nc`, `git`, `rm`, `mv`, `env`, etc.); add unit tests (`bash check.sh unit`).
- [x] 1.4 Implement diff-first edit salvage in `StageController.run_agentic_edit` (`autofixer/workflows/stages.py`) so non-security `RejectedReply` errors (malformed JSON, unexpected keys, empty final response) salvage validated disk edits via `collect_patch_from_dir` and synthesize summary via fast tier or fallback; add unit tests (`bash check.sh unit`).
- [x] 1.5 Add `[defaults]` support to `ModelCatalog` and live SQLite `runtime_flags` model override resolution (per-project -> global -> profile -> catalog defaults, prioritizing single reliable `worker` model) in `autofixer/llm/router.py` and `autofixer/observability/store.py`; add unit tests (`bash check.sh unit`).
- [x] 1.6 Expose live runtime model switching across Control API (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`), MCP (`autofixer_list_models`, `autofixer_set_models`), Telegram (`/model`), built-in Web UI / Mini App, and Herdr mod (`clients/herdr-mod/main.js`), plus `auto_merge` badge display (no retry-strong buttons); verify with unit/API tests, `node --check`, and `herdr-app check` (`bash check.sh all`).

## 2. Echelon 2: Streamline Workflow Pipeline and Eliminate Routine Approval Friction

- [x] 2.1 Remove ticket secret hard-rejection in `autofixer/workflows/engine.py` and disable ticket/comment/prompt sanitization by default (`autonomy.sanitize_tickets = False`, redacting only if explicitly enabled); verify with workflow unit tests (`bash check.sh unit`).
- [x] 2.2 Decompose `WorkflowEngine._execute_run` in `autofixer/workflows/engine.py` into focused stage helpers and switch the default agentic flow to single-session `work -> verify -> fix -> review` (`models.investigate_first = False` and `models.plan_review = False` by default, both preserved when explicitly opted in); persist validated partial patches as SQLite checkpoints across retries/restarts; verify with workflow unit tests (`bash check.sh unit`).
- [x] 2.3 Honor `autonomy.skip_intermediate_approvals = True` across `autofixer/workflows/engine.py` and `autofixer/cli.py` to skip routine `triage_confirm`, `audit_confirm`, `feature_plan`, `plan_review_rejected`, and non-competing `open_pr_overlap` approval pauses, and update `autofixer/workflows/supervisor.py` so `mcp_capability_needed` does not cascade-block unrelated tasks onto an already-failing shared blocker; verify with workflow and supervisor tests (`bash check.sh all`).

## 3. Echelon 3: Shared Multi-Repo Merge Executor, Opt-In `auto_merge`, `AGENTS.md`, and Verification

- [x] 3.1 Extract `autofixer/vcs/merge.py` containing `evaluate_auto_merge_eligibility` and shared `execute_run_merge_chain` (preflight conflict/status check + sequential `merge_order` merge + idempotent skip of already-merged repos), and refactor `ControlService.merge_run_prs` to use it; verify with VCS and Control API tests (`bash check.sh unit`).
- [x] 3.2 Wire opt-in post-publish autonomous merge into `WorkflowEngine` (gated by `autonomy.auto_merge` in `"low_risk"` / `"all"`, green offline `verify`, confirmed independent `review`, clean `git merge-tree`, `require_human_merge_paths`, and `SelfRepairGuard.FROZEN_SAFETY_PATTERNS` + `allow_auto_merge_self_repair` for `self_repair`), reusing post-merge hooks (run `merged`, tracker `done`, dependent unblocking, opt-in `runtime_deploy`, and notification) and falling back cleanly to `published` on blockers; add unit tests (`bash check.sh unit`).
- [x] 3.3 Update `AGENTS.md` (removing outdated rigid auto-merge/sanitization bans while keeping core container isolation and public-repo hygiene) and `STATE.md`, then run full Docker verification (`bash check.sh all`), `herdr-app check`, and `test_repo_hygiene.py`.

## Workflow follow-up

- After `bash check.sh all` is green and all tasks are checked, archive the change via `openspec archive autonomous-streamlined-pipeline --yes`.
- Outside this public repository, update external `~/.config/autofixer/models.toml` (`[defaults]` with a reliable strong model) and `~/.config/autofixer/profiles/*/*.toml` (`auto_merge = "all"`, `sanitize_tickets = false`, etc.) upon operator confirmation.
