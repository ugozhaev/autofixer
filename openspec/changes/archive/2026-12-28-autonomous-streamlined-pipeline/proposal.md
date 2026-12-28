# Proposal: Autonomous Streamlined Pipeline, Runtime Model Switching, and Opt-In Auto-Merge

## Why

Empirical telemetry from live multi-repo operations shows that the current 12-stage workflow and 10 intermediate approval gates create high operational friction and low throughput: only ~23% of touched tasks reach merge, with ~84% of plan/edit failures caused by platform self-inflicted errors (brittle post-hoc shell-command allowlist rejections, strict stdout JSON parsing discarding valid workspace edits, false-positive source-code secret regexes, multi-container cold restarts across subtasks, and worker crashes without progress checkpoints) rather than model capability limits. Furthermore, switching models requires editing 6–8 fields across every external profile and restarting services, and every single PR—even verified, independently reviewed fixes—requires manual operator merge intervention.

## What Changes

- **Streamlined single-session diff-first agentic execution (`staged-agentic-execution`)**:
  - Replace the mandatory multi-container `audit -> Phase 1 -> plan_review -> N subtasks` chain with a single cohesive `work -> verify -> fix -> review` loop by default (keeping `investigate_first` and `plan_review` as opt-in flags, defaulting to `false`).
  - Make on-disk `/workspace` diffs the source of truth for `run_agentic_edit`: recover validated disk edits whenever the agent finishes with malformed JSON, unexpected keys, or an empty final text response instead of discarding completed work, generating the PR summary via the fast tier if needed.
  - Replace brittle `shlex`-failing post-hoc shell allowlist rejections in `AgyProvider` with resilient security checks that never reject benign workspace search/read pipelines (multiline `grep`/`for`/`awk`, quoted regexes, subshells inside `/workspace`) while continuing to block sensitive host/auth paths (`/run`, `/etc`, `/proc`, `/sys`, `/root`, non-MCP `/tmp/.gemini`) and network/mutation binaries (`curl`, `wget`, `ssh`, `nc`, `git`, `rm`, `mv`, `chmod`, etc.).
  - Eliminate routine intermediate human approval gates (`triage_confirm`, `audit_confirm`, `feature_plan`, `plan_review_rejected`, non-blocking `open_pr_overlap`, and cascading shared-blocker `mcp_capability_needed` freezes) so tasks run autonomously to completion or a clean terminal state without blocking unrelated work.
  - Decompose the ~1,800-line `WorkflowEngine._execute_run` method into focused, testable stage helpers and persist validated partial patches across attempts/restarts.
- **Configurable ticket sanitization and high-precision source secret guard (`observability-and-sanitization`)**:
  - **BREAKING (policy default configurable):** Add `autonomy.sanitize_tickets` (default `true` in core for public-repo safety, overridable to `false` in operator profiles). When `false`, ticket text/comments pass through to models verbatim without redaction or `intake_sanitize` rejection; when `true`, suspected secrets/PII in tickets are redacted instead of hard-rejecting the ticket.
  - Remove the overly broad `SOURCE_LITERAL_SECRET_RE` regex from `validate_source_text` (which false-positives on normal code handling token/masking strings), retaining strict fail-closed blocking on real-shaped credentials (`PRIVATE_KEY_HEADER_RE` and `TOKEN_RE`: private key headers, `sk-*`, `ghp_*`, `glpat-*`, `AKIA*`, bot tokens, long Bearer/Basic literals).
- **Global model defaults and instant runtime model switching (`llm-routing-and-vpn`, `project-profiles`, `control-api-and-interfaces`)**:
  - Support a `[defaults]` section in `models.toml` and simplified model roles (`worker`, `strong_worker`, `reviewer`, `reviewer_fallback`, `fast`) with full backwards compatibility for legacy `low`/`medium`/`high`/`planner`/`triage` profile fields.
  - Add SQLite-backed runtime model overrides (global and per-project) applied live in `ModelRouter` without editing TOML files or restarting services, plus automatic escalation to `strong_worker` on retry and a one-click "retry on strong model" action.
  - Expose Control API endpoints (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`, `POST /api/v1/tasks/{id}/{key}/retry-strong`), MCP tools, Telegram `/model` command, and 1-click model selectors in Web UI / Telegram Mini App and Herdr mod.
- **Opt-in policy-gated autonomous PR merge (`multi-repo-vcs`, `project-profiles`, `control-api-and-interfaces`)**:
  - **BREAKING (replaces unconditional "never auto-merge" rule with safe-by-default operator policy):** Extract a shared sequential multi-repo merge executor and add `autonomy.auto_merge` (`"off"` default | `"low_risk"` | `"all"`), `auto_merge_max_files`, `auto_merge_max_lines`, and `require_human_merge_paths`.
  - When enabled by operator profile policy, automatically merge published PRs in `merge_order` immediately after all mandatory gates pass (offline `verify` green, independent `review` approved, `git merge-tree` conflict-free, and no modified file matches `require_human_merge_paths` or frozen self-repair safety patterns), then close the tracker task (`done`), unblock dependents, trigger opt-in runtime deploy (if `self_repair`), and send a concise summary notification.
  - Keep `"off"` as the default in the open-source core so zero repositories auto-merge unless explicitly opted in by the operator's external trusted profile.

## Capabilities

### New Capabilities

_(None — all changes extend or refine existing capabilities.)_

### Modified Capabilities

- `staged-agentic-execution`: Streamline default agentic workflow into a single-session `work -> verify -> fix -> review` loop, add diff-first edit salvage on JSON/empty-reply errors, harden `AgyProvider` shell validation against false positives, and remove routine intermediate approval pauses and cascading MCP blocker freezes.
- `observability-and-sanitization`: Add opt-in `sanitize_tickets` policy (never hard-rejecting tickets on secret-like text, allowing verbatim pass-through when disabled) and narrow `validate_source_text` to high-precision real credential patterns without `SOURCE_LITERAL_SECRET_RE` false positives.
- `llm-routing-and-vpn`: Support `[defaults]` in `models.toml`, simplified `worker`/`strong_worker`/`reviewer`/`fast` slots with legacy fallback, and live SQLite-backed global and per-project runtime model overrides.
- `project-profiles`: Extend profile schema with `autonomy.auto_merge`, risk threshold / human-merge path rules, `autonomy.sanitize_tickets`, `autonomy.skip_intermediate_approvals`, and simplified `[models]` fields inheriting from `models.toml [defaults]`.
- `multi-repo-vcs`: Share sequential multi-repo PR merge execution between manual operator merge and opt-in policy-gated autonomous merge after green verify, review, and conflict checks.
- `control-api-and-interfaces`: Add runtime model inspection/override endpoints (`GET/POST /api/v1/models`, `POST /api/v1/projects/{id}/models`), strong-model task retry endpoint, MCP tools, Telegram `/model` command, and UI controls in Web UI and Herdr mod.

## Impact

- **Core workflow & LLM:** `autofixer/workflows/engine.py`, `autofixer/workflows/stages.py`, `autofixer/workflows/supervisor.py`, `autofixer/llm/providers.py`, `autofixer/llm/router.py`, `autofixer/core/security.py`, `autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/cli.py`.
- **VCS & Control API / UI:** `autofixer/vcs/publish.py` (or shared `autofixer/vcs/merge.py`), `autofixer/observability/store.py`, `autofixer/control/service.py`, `autofixer/control/http.py`, `autofixer/control/mcp.py`, `autofixer/messengers/telegram.py`, `autofixer/control/web_ui.py` (or web static assets), `clients/herdr-mod/main.js`.
- **Docs & Invariants:** Update `AGENTS.md` and `STATE.md` to reflect opt-in `auto_merge` and `sanitize_tickets` operator policies while keeping safe defaults in the public repository.
- **Out of scope / Deferred:** Moving provider auth tokens out of the `author` container into a host-side auth proxy (tracked separately if needed after shell-audit hardening); staging environment e2e verification before merge (existing backlog item).
