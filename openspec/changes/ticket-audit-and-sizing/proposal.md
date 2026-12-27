# Proposal

## Why

Autonomous execution against large or aged issue backlogs risks wasting tokens, duplicating work, or damaging current code when tickets were already resolved outside the tracker, superseded by refactors, discussed in later comments, or lack concrete scope. Today `autofixer` classifies complexity from ticket title/description alone, does not inspect Git history/active branches or ticket comments before coding, and treats aged backlog items identically to fresh incoming bugs.

## What Changes

- Add a two-step pre-flight ticket staleness and relevance audit before code modification:
  - Step 1 (zero-token Git inspection): inspect `git log --since=<task.created_at>`, search commits and branches (`git branch -a`, `repair/*`) mentioning the ticket key, and capture changed paths and commit subjects.
  - Step 2 (cheap triage-tier LLM audit grounded in Git evidence, hydrated ticket comments, and bounded workspace files): emit a structured verdict (`still_valid`, `already_done`, `partially_done`, `obsolete`, `needs_info`, `needs_approval`) with evidence paths/commits and optional narrowed scope for `partially_done`.
- Enrich `Task` and tracker adapters (`Vibe`, `GitHub Issues`, `Forgejo Issues`, `InMemoryTracker`) to preserve `created_at` and hydrate ticket comments so both audit and planning see post-creation discussions.
- Add post-exploration scope and risk sizing (`low` / `medium` / `high`) using actual explored repo/file counts and configurable sensitive-path patterns (e.g., migrations, auth, billing, infra) before starting `StageController`, plus `repro-first` already-fixed detection when a generated bug reproducer already passes on the base revision.
- Add fresh-first queue ordering and configurable per-project backlog guardrails (`[backlog]` in external profiles: `stale_after_days`, `daily_backlog_limit`, `daily_backlog_cost_usd`, `skip_task_types`, `audit_required`, `risk_paths`) backed by SQLite usage tracking.
- Add a safe `autofixer audit` CLI mode that runs pre-flight staleness audits in dry-run (read-only) mode over pending board tasks and outputs a structured report without claiming tasks or modifying code.

## Capabilities

### New Capabilities
- `ticket-staleness-audit`: Two-step Git + LLM pre-flight audit of pending tickets (including hydrated comments, active branch/commit checks, structured verdicts, and read-only `autofixer audit` CLI).
- `scope-aware-sizing`: Post-exploration complexity sizing, sensitive-path approval gating, Epic/no-criteria filtering, and `repro-first` already-fixed short-circuiting.
- `backlog-priority-quotas`: Fresh-first task scheduling and per-project daily count/cost quotas separating aged backlog work from fresh incoming tickets.

### Modified Capabilities

## Impact

- Affected modules: `autofixer/core/models.py`, `autofixer/core/profiles.py`, `autofixer/core/budgets.py`, `autofixer/observability/store.py`, `autofixer/trackers/base.py`, `autofixer/trackers/vibe.py`, `autofixer/trackers/github_issues.py`, `autofixer/trackers/forgejo_issues.py`, `autofixer/vcs/git_audit.py` (new), `autofixer/workflows/auditor.py` (new), `autofixer/workflows/engine.py`, `autofixer/cli.py`, `examples/project-single.toml`.
- Zero new runtime dependencies; preserves strict two-container isolation (`author` has no repo checkout; Git inspection runs read-only on the host/coordinator before invoking the isolated `author` LLM).
- Deferred / out of scope: Cross-board semantic duplicate search across closed PRs on external hosting APIs (local branch/commit + board checks are covered in this phase; remote PR search can be layered later per hosting provider).
