# Design

## Context

See `proposal.md` for motivation. Currently `Task` lacks `created_at`, `VibeTracker.get_task` does not fetch comments, `WorkflowEngine.execute` jumps straight from `RepoExplorer` to `StageController.generate_plan`, and `_run_poll_cycle` iterates `pending` tasks in raw board order without distinguishing fresh bugs from an aged backlog.

## Goals / Non-Goals

**Goals:**
- Zero-token Git pre-flight inspection + cheap triage-tier LLM staleness audit grounded in commits, branches, comments, and current files.
- Safe dry-run `autofixer audit` CLI for evaluating an existing backlog before enabling autonomous edits.
- Post-exploration scope/risk sizing, `repro-first` already-fixed short-circuit, and fresh-first + daily backlog quota scheduling.

**Non-Goals:**
- Remote hosting API search across closed PRs of third-party forks (local repo Git refs/branches and board comments cover this phase).
- Automatic closing/deletion of board tickets (auditor only posts findings/comments and transitions or leaves for human confirmation).

## Decisions

### 1. Data Model & Profile Extensions (`core/models.py`, `core/profiles.py`)
- Add `created_at: str = ""` to `Task` (ISO-8601 UTC string parsed from Vibe `createdAt`, GitHub/Forgejo `created_at`).
- Add immutable `BacklogPolicy` to `ProjectProfile`:
  ```toml
  [backlog]
  audit_required = true
  stale_after_days = 14
  daily_backlog_limit = 3
  daily_backlog_cost_usd = 5.0
  skip_task_types = ["Epic"]
  risk_paths = ["**/migrations/**", "**/auth/**", "**/billing/**", "**/infra/**"]
  ```
- Add `AuditVerdict` dataclass (`status`, `confidence`, `rationale`, `evidence_commits`, `evidence_paths`, `remaining_scope`, `recommended_complexity`, `tokens`, `cost_usd`).

### 2. Zero-Token Git Audit (`autofixer/vcs/git_audit.py`)
- `collect_git_evidence(profile, task, bases)` runs read-only `git_run(...)` calls on each repo:
  - `git log --since=<created_at> --max-count=30 --name-only --pretty=format:...` (when `task.created_at` is set; otherwise last 15 commits) to count recent commits and changed paths.
  - `git log --grep=<task.key> --max-count=10 --pretty=format:...` to detect commits explicitly referencing the ticket key.
  - `git for-each-ref --format=%(refname:short) refs/heads refs/remotes` filtered case-insensitively for `task.key` (separating `repair/<key>-*` autofixer branches from human branches).
- Returns a bounded, redacted `GitAuditEvidence` dict suitable for zero-token gating and LLM context.

### 3. Pre-Flight Auditor & Scope Sizer (`autofixer/workflows/auditor.py`)
- `TicketAuditor.audit(profile, task, ws, files_by_repo, run_id)`:
  1. Deterministic pre-checks (0 tokens):
     - If `task.task_type` in `profile.backlog.skip_task_types` -> `status="skipped_type"`.
     - Collect `GitAuditEvidence`. If an active non-autofixer branch references `task.key` -> `status="needs_approval"` (human work in progress).
  2. Cheap triage-tier LLM audit (strict JSON schema + `context` hash) using redacted `task` (title, description, comments, `created_at`), `GitAuditEvidence`, and explored `files_by_repo`:
     - Emits `verdict` (`still_valid` | `already_done` | `partially_done` | `obsolete` | `needs_info` | `needs_approval`), `confidence`, `rationale`, `evidence_commits`, `evidence_paths`, `remaining_scope`, `recommended_complexity`.
  3. Deterministic post-exploration sizing (`compute_effective_complexity`):
     - Combines classifier/auditor complexity with explored repo count and file count (`len(repos) > 1` -> at least `medium`; `file_count >= 6` or `len(repos) >= 3` -> `high`).
     - Checks `profile.backlog.risk_paths` against explored/planned paths -> if matched and not yet approved, pauses as `awaiting_approval` (`kind="risk_path"`).

### 4. Repro-First Short-Circuit & Workflow Integration (`workflows/engine.py`)
- In `WorkflowEngine.execute()`:
  - When `self.auditor` is provided and `profile.backlog.audit_required` is true (unless `approved_plan` already cleared audit): run `TicketAuditor.audit(...)`.
  - On `already_done` / `obsolete` / `needs_info` / `skipped_type`: record run & journal event, return non-editing `WorkflowOutcome` (`status=verdict.status`) with human-readable summary & evidence.
  - On `needs_approval`: create pending approval in SQLite and return `status="awaiting_approval"`.
  - On `partially_done`: inject `remaining_scope` into the task context passed to `StageController`.
- During verification in bugfix loop: if `verification.repro_failed_before is False` and `verification.repro_passed_after is True` (meaning the reproducer already passes on base `HEAD`), stop immediately with `status="not_reproducible"` instead of retrying edits.

### 5. Fresh-First Scheduler & Backlog Quotas (`observability/store.py`, `core/budgets.py`, `cli.py`)
- Add `is_backlog INTEGER NOT NULL DEFAULT 0` column to `runs` (via safe `ALTER TABLE` migration if missing on existing SQLite DBs) and a `get_daily_backlog_usage(day, project_id)` query counting non-fresh runs and their cost today.
- In `cli.py`: sort pending tasks fresh-first (`age <= stale_after_days` before `age > stale_after_days`), filter out tasks blocked by `skip_task_types` or exhausted daily backlog quota, and add `autofixer audit` CLI subcommand.
- Hydrate comments in `VibeTracker.get_task` (calling `list_task_comments` if available), `GitHubIssuesTracker.get_task` (`GET .../comments`), and `ForgejoIssuesTracker.get_task` (`GET .../comments`), keeping `list_pending` lightweight.

## Risks / Trade-offs

- **[SQLite schema migration on existing live `state.db`]** → Perform idempotent `PRAGMA table_info(runs)` check and `ALTER TABLE runs ADD COLUMN is_backlog INTEGER NOT NULL DEFAULT 0` in `StateStore.__init__` so existing state persists untouched.
- **[False `already_done` verdicts on low-confidence LLM audit]** → Require `confidence >= 0.75` for `already_done`/`obsolete`; below threshold, route to `needs_approval` rather than silently dismissing a real bug.
- **[Extra API call for comment hydration]** → Only hydrate comments in `get_task()` (on claimed or explicitly audited tasks), never inside `list_pending()` polling.
