# Design: Autonomous Streamlined Pipeline, Runtime Model Switching, and Opt-In Auto-Merge

## Context

See `proposal.md` for empirical motivation and failure metrics. Currently:
- `WorkflowEngine._execute_run` in `autofixer/workflows/engine.py` (~1,800 lines in one method) chains up to 12 stages (`intake_sanitize -> precheck -> TicketAuditor -> feature_plan -> Phase 1 -> plan_review -> overlap -> N subtasks -> verify -> review -> pre-publish checks -> publish`) with 10 distinct approval pause kinds.
- `AgyProvider._is_safe_readonly_command` runs a post-hoc `shlex` parser after `agy` finishes, rejecting benign workspace search pipelines on quote/loop edge cases and throwing away completed work.
- `StageController.run_agentic_edit` only salvages on-disk edits on exact `"empty model response"` / `"no valid JSON object"` strings, discarding edits on JSON syntax errors or unexpected schema keys.
- `validate_source_text` in `autofixer/core/security.py` includes `SOURCE_LITERAL_SECRET_RE`, triggering false positives on normal source code mentioning `token`/`password` literals (such as log masking logic).
- `ModelRouter` reads static 8-field `[models]` tables duplicated across profiles with no `[defaults]` in `models.toml` and no runtime override mechanism.
- `ControlService.merge_run_prs` implements preflight conflict check + sequential `merge_pr` + post-merge hooks only for manual HTTP requests, with no autonomous invocation path.

## Goals / Non-Goals

**Goals:**
- Reduce default workflow execution to 4 clear stages (`intake -> work -> verify+review -> publish+optional auto-merge`) while preserving opt-in flags for legacy Phase 1 / plan review where explicitly requested.
- Eliminate platform self-inflicted failures (diff-first salvage, resilient shell audit, high-precision secret guard, zero cascading `mcp_gap` freezes).
- Make switching to a stronger model a 1-click live action (global or per-project) backed by SQLite `runtime_flags` + `[defaults]` in `models.toml`.
- Share one sequential multi-repo PR merge service between manual `ControlService.merge_run_prs` and opt-in policy-gated autonomous merge (`autonomy.auto_merge = "off" | "low_risk" | "all"`).
- Keep all defaults in the public open-source core safe (`auto_merge = "off"`, `sanitize_tickets = true`, frozen self-repair safety guardrails intact).

**Non-Goals:**
- Re-architecting `author` container authentication into a host-side OAuth proxy (separate future work if needed).
- Adding a staging environment e2e verification layer before merge (existing backlog item).
- Dropping backwards compatibility with existing TOML profiles using `low`/`medium`/`high`/`planner`/`triage`.

## Decisions

### 1. Diff-First Agentic Session & Single-Loop Engine Decomposition
- **Decision:** Default `models.investigate_first = False` and `models.plan_review = False`. Extract focused helper methods from `WorkflowEngine._execute_run` (`_prepare_ticket_context`, `_run_work_verify_review_loop`, `_publish_and_maybe_automerge`, `_handle_conflict_resolution`) so each phase is independently testable.
- **Diff-first salvage (`autofixer/workflows/stages.py`):** In `run_agentic_edit`, catch `RejectedReply` for ANY formatting/schema/empty-output failure (`not` hard security violations like `disallowed agentic tool`, `disallowed MCP tool`, `disallowed shell command`, `disallowed write tool`). When `collect_patch_from_dir(profile, baseline, work_dir)` returns a valid non-empty `PatchSet`, accept it as the attempt's patch and synthesize a clean `cause`/`summary` via the `fast` tier (with deterministic fallback) from the unified diff.
- **Checkpoint persistence:** Persist validated partial `PatchSet` file maps in SQLite `runtime_flags` (key `checkpoint:<project_id>:<task_key>`, bounded JSON, cleared on terminal `merged`/`failed`/`already_done`) so even a worker restart/crash resumes from validated edits instead of restarting from scratch.
- **Alternative considered:** Removing JSON output schema from `agy` entirely. Rejected because structured replies remain useful when the model succeeds cleanly (carrying `cause`, `summary`, `missing_mcp_capabilities`, `needs_info`), whereas diff-first salvage achieves 100% resilience without breaking structured signals.

### 2. Resilient Shell Audit in `AgyProvider`
- **Decision:** Replace brittle `shlex.shlex(..., posix=True)` rejection in `AgyProvider._is_safe_readonly_command` with a two-layer safety check:
  1. Hard substring/regex block on sensitive paths outside `/workspace` (`/run`, `/etc/`, `/proc/`, `/sys/`, `/root`, `/tmp/.gemini` outside `/tmp/.gemini/antigravity-cli/mcp`, path traversal `..` combined with sensitive prefixes) and output file redirections outside `/dev/null` (`>` / `>>` not targeting `/dev/null` or `>&1`).
  2. Word-boundary command-position block on forbidden binaries (`curl`, `wget`, `ssh`, `scp`, `sftp`, `rsync`, `nc`, `ncat`, `netcat`, `socat`, `rm`, `rmdir`, `mv`, `chmod`, `chown`, `sudo`, `su`, `env`, `printenv`, `kill`, `pkill`, `dd`, `mkfs`, `git`) and mutating `find` flags (`-exec`, `-execdir`, `-ok`, `-okdir`, `-delete`, `-fprint*`).
  3. Never fail merely because of `shlex` unbalanced quotes, multiline `for`/`while` loops, `$(grep ...)` inside `/workspace`, or complex `grep -E` / `awk` / `sed` patterns.
- **Alternative considered:** Disabling `run_command` completely in `agy`. Rejected because `agy` relies on `grep`/`find` for fast cross-repo search across large multi-repo workspaces; removing false positives preserves speed while keeping the exact same sensitive-path & exfiltration boundary.

### 3. Ticket Sanitization Policy & High-Precision Source Guard
- **Decision:**
  - Add `autonomy.sanitize_tickets: bool = True` to `AutonomyPolicy` (`autofixer/core/models.py`, `autofixer/core/profiles.py`).
  - In `WorkflowEngine`: remove the hard `status = "rejected"` branch on `contains_secrets(task.title/description)`. When `sanitize_tickets = True`, redact ticket fields via `redact_text(...)` and proceed; when `sanitize_tickets = False`, pass ticket text/comments verbatim to the agent.
  - In `autofixer/core/security.py`: remove `SOURCE_LITERAL_SECRET_RE` from `validate_source_text`. Keep strict fail-closed checks on null bytes, `PRIVATE_KEY_HEADER_RE`, and `TOKEN_RE` (and optional `strict_pii`). Keep `redact_text` intact for external logs/telemetry where needed.
- **Alternative considered:** Trying to tune `SOURCE_LITERAL_SECRET_RE` with an exclusion wordlist (`ANONYM`, `redacted`, `masked`, ...). Rejected because source code in arbitrary languages will always have benign string constants assigned to fields named `token`/`password`; high-precision real-token prefixes (`sk-`, `ghp_`, `glpat-`, `AKIA`, PEM headers, bot tokens) have near-zero false positives.

### 4. Eliminating Routine Intermediate Approvals & Cascading MCP Freezes
- **Decision:** Add `autonomy.skip_intermediate_approvals: bool = True`.
  - When enabled: skip `triage_confirm` (route directly to top candidate project), skip `audit_confirm` / `TicketAuditor` in streamlined mode, skip `feature_plan` pause (execute feature directly and rely on `verify` + `review` + merge gate), skip `plan_review_rejected` pause, and treat non-competing `open_pr_overlap` as informational context rather than a hard pause.
  - In `SupervisorEngine`: stop merging unrelated `mcp_capability_needed` tasks into a single reused blocker ticket when that blocker already has failed attempts or belongs to a different domain/capability. Limit each `mcp_gap` auto-ticket to its own specific gap (or allow the task to continue best-effort on static code analysis when possible) so one broken ticket never freezes the queue.

### 5. Simplified Global Model Defaults & Live Runtime Model Overrides
- **Decision:**
  - **Catalog schema (`models.toml`):** Add optional `[defaults]` table parsed into `ModelDefaults(worker, strong_worker, reviewer, reviewer_fallback, fast)` on `ModelCatalog`.
  - **Profile schema (`ModelPolicy`):** Add optional `worker`, `strong_worker`, `fast`, `plan_review` fields. Resolution order for each role:
    1. Per-project runtime override in SQLite (`runtime_flags` key `model_override:project:<project_id>`).
    2. Global runtime override in SQLite (`runtime_flags` key `model_override:global`).
    3. Explicit project profile field (`models.worker` / legacy `models.low`/`medium`/`high`, `models.strong_worker` / legacy `models.high`, `models.reviewer`, `models.fast` / legacy `models.triage`).
    4. `models.toml [defaults]`.
  - **One-shot strong retry:** SQLite flag `force_strong:<project_id>:<task_key>` consumed when the worker starts the task, forcing `strong_worker` from attempt 1.
  - **Storage schema:** Reuse existing SQLite `runtime_flags` table (`key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT`) — zero destructive DB migrations required.
  - **Control API / Interfaces:**
    - `ControlService.get_models(auth)` / `set_models(auth, *, project_id=None, worker=None, strong_worker=None, reviewer=None, fast=None, reset=False)` / `retry_task_strong(auth, project_id, task_key)`.
    - HTTP routes in `autofixer/control/http.py`: `GET /api/v1/models`, `POST /api/v1/models`, `POST /api/v1/projects/{project_id}/models`, `POST /api/v1/tasks/{project_id}/{task_key}/retry-strong`.
    - MCP tools (`autofixer_list_models`, `autofixer_set_models`), Telegram `/model` command, Web UI / Herdr compact switcher + "Повторить на сильной модели" button.

### 6. Shared Sequential PR Merge Executor & Opt-In `auto_merge`
- **Decision:** Extract `autofixer/vcs/merge.py` (`evaluate_auto_merge_eligibility` + `execute_run_merge_chain`) used by both `ControlService.merge_run_prs` and `WorkflowEngine._publish_and_maybe_automerge`.
- **Eligibility contract (`evaluate_auto_merge_eligibility`):**
  - `profile.autonomy.auto_merge == "off"` -> ineligible (`"auto_merge disabled"`).
  - `profile.mode == "self_repair"` and not `profile.autonomy.allow_auto_merge_self_repair` -> ineligible (`"self_repair auto_merge disabled"`).
  - Any changed file in `PatchSet` matches `profile.autonomy.require_human_merge_paths` (or `SelfRepairGuard.FROZEN_SAFETY_PATTERNS` for `self_repair`) -> ineligible with matched paths.
  - `verify_passed` must be `True` and `review_approved` must be `True` -> otherwise ineligible.
  - If `auto_merge == "low_risk"`: require `work_type != "feature"`, `total_files <= auto_merge_max_files`, and `total_changed_lines <= auto_merge_max_lines`.
  - If `auto_merge == "all"`: eligible once verify, review, conflict check, and `require_human_merge_paths` pass.
- **Post-merge hook reuse:** On successful autonomous merge, run the exact same post-merge steps as manual merge (mark run `merged`, transition tracker to `tracker.done`, post concise comment, unblock dependent tasks, run opt-in `runtime_deploy` for `self_repair`, emit `pr_merged` / `auto_merged` event and notification). On any hosting error or blocker, keep run `published` cleanly for manual merge.

## Package Layout & Module Contracts

- `autofixer/core/models.py` & `autofixer/core/profiles.py`: extended `AutonomyPolicy` & `ModelPolicy` + strict validation.
- `autofixer/core/security.py`: narrow `validate_source_text` (drop `SOURCE_LITERAL_SECRET_RE`).
- `autofixer/llm/providers.py`: resilient `AgyProvider._is_safe_readonly_command`.
- `autofixer/llm/router.py`: `ModelDefaults`, runtime override resolution via `StateStore`, `select_worker_tier` / `select_strong_worker_tier` / `select_fast_tiers`.
- `autofixer/vcs/merge.py` (new): shared `evaluate_auto_merge_eligibility` + `execute_run_merge_chain` (preflight + sequential merge + structured result).
- `autofixer/workflows/stages.py`: diff-first edit salvage + diff-based summary synthesis fallback.
- `autofixer/workflows/engine.py`: decomposed `_execute_run`, streamlined default loop, checkpoint persistence, configurable ticket sanitization, opt-in auto-merge invocation.
- `autofixer/workflows/supervisor.py`: non-cascading `mcp_gap` handling & checkpoint cleanup.
- `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/control/mcp.py`, `autofixer/messengers/telegram.py`, `autofixer/control/web_ui.py` (or static web assets), `clients/herdr-mod/main.js`: model switcher, strong retry, shared merge executor, `auto_merge` visibility.

## Risks / Trade-offs

- **[Risk] Autonomous merge could merge an unintended change if project tests are weak** → Mitigation: `auto_merge` defaults to `"off"` in core; even under `"all"`, offline `verify`, independent `review` (stronger model), clean `git merge-tree`, and `require_human_merge_paths` remain mandatory gates, and every auto-merge emits a PR link + commit SHA notification for instant audit/revert.
- **[Risk] Disabling `sanitize_tickets` sends raw ticket text to configured LLM providers** → Mitigation: Opt-in per operator external profile (`sanitize_tickets = false`); core default stays `true`; source-code `validate_source_text` still blocks real PEM keys and API tokens from ever entering commits.
- **[Risk] Removing `shlex` strictness in `AgyProvider` could miss obfuscated shell exfiltration** → Mitigation: `author` container already enforces `cap_drop: [ALL]`, `read_only: true`, `no-new-privileges`, sanitized `/workspace` (no `.git`/repo secrets), and explicit substring/word-boundary blocks on `/run`, `/etc/`, `/proc/`, `/sys/`, `/root`, and network/mutation binaries (`curl`/`wget`/`ssh`/`nc`/`env`/`git`/`rm`).
- **[Risk] Existing unit tests assert old `investigate_first=True`, `never auto-merge`, or `SOURCE_LITERAL_SECRET_RE` behavior** → Mitigation: Update affected unit tests explicitly alongside new contract tests and verify full `bash check.sh all` in Docker after each phase.

## Migration Plan

1. **Echelon 1 (Stop Self-Inflicted Failures + Sanitization + Model Switching):** Ship diff-first edit salvage, resilient `AgyProvider` shell audit, `validate_source_text` fix, `sanitize_tickets` option, `models.toml [defaults]`, and live SQLite runtime model overrides + Control API/UI/Telegram switcher. Verify `bash check.sh all`.
2. **Echelon 2 (Streamline Workflow Engine & Remove Routine Approvals):** Decompose `engine.py`, default to single-session `work -> verify -> fix -> review` loop, add checkpoint carry-over, disable routine intermediate approval pauses (`skip_intermediate_approvals`), and eliminate cascading `mcp_gap` freezes. Verify `bash check.sh all`.
3. **Echelon 3 (Shared Merge Executor & Opt-In `auto_merge`):** Extract `autofixer/vcs/merge.py`, wire `evaluate_auto_merge_eligibility` + post-publish auto-merge with full post-merge hooks, update `AGENTS.md` and `STATE.md`, verify `bash check.sh all` + `herdr-app check` + `node --check`.
4. **Operator External Profile Rollout (post-merge, outside repo):** Operator enables `[defaults]` in `~/.config/autofixer/models.toml` and desired `sanitize_tickets = false` / `auto_merge = "all"` in external profiles under `~/.config/autofixer/profiles/`. Rollback at any time is a single flag flip (`auto_merge = "off"` or runtime model reset) with zero schema rollback needed.
