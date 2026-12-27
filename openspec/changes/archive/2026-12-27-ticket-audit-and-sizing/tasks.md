# Tasks

## 1. Task Metadata, Comment Hydration & Backlog Policy

- [x] 1.1 Extend `Task` (`created_at`), add `BacklogPolicy` and `AuditVerdict` in `autofixer/core/models.py`, and parse/validate `[backlog]` in `autofixer/core/profiles.py` (with sanitized example in `examples/project-single.toml`); verify profile validation and defaults with unit tests in `tests/core/test_profiles_and_security.py`.
- [x] 1.2 Hydrate `created_at` and task comments in `VibeTracker`, `GitHubIssuesTracker`, `ForgejoIssuesTracker`, and `InMemoryTracker` (fetching comments in `get_task` only, keeping `list_pending` lightweight), and verify with tracker unit tests in `tests/trackers/test_trackers_and_poller.py`.

## 2. Two-Step Git + LLM Staleness Audit & Dry-Run CLI

- [x] 2.1 Implement zero-token read-only Git audit helper `autofixer/vcs/git_audit.py` (`git log --since`, key grep in commits, local/remote branch detection distinguishing `repair/*` from developer branches), and verify against synthetic multi-repo Git repositories in `tests/workflows/test_audit_and_sizing.py`.
- [x] 2.2 Implement `TicketAuditor` in `autofixer/workflows/auditor.py` combining deterministic pre-checks (`skip_task_types`, active developer branch gating) with triage-tier LLM staleness audit (`still_valid`, `already_done`, `partially_done`, `obsolete`, `needs_info`, `needs_approval`, confidence gate >= 0.75) and `autofixer audit` read-only CLI in `autofixer/cli.py`; verify all verdicts and dry-run non-mutation with unit tests in `tests/workflows/test_audit_and_sizing.py`.

## 3. Post-Exploration Scope Sizing, Risk Gates & Repro-First Short-Circuit

- [x] 3.1 Implement post-exploration complexity sizing (`compute_effective_complexity`) and `risk_paths` approval gating in `autofixer/workflows/auditor.py` and integrate pre-flight audit, `partially_done` scope narrowing, risk approval pause, and `repro-first` (`not_reproducible`) short-circuit into `WorkflowEngine.execute` (`autofixer/workflows/engine.py`); verify all workflow branches with unit tests in `tests/workflows/test_audit_and_sizing.py`.

## 4. Fresh-First Scheduling & Daily Backlog Quotas

- [x] 4.1 Add safe idempotent `runs.is_backlog` SQLite migration and `get_daily_backlog_usage` query in `autofixer/observability/store.py`, add backlog quota checks in `autofixer/core/budgets.py`, and wire fresh-first ordering + `skip_task_types` + daily backlog quota enforcement into `_run_poll_cycle` in `autofixer/cli.py`; verify migration on existing DBs, fresh-first ordering, and backlog quota deferral with unit tests in `tests/core/test_lease_and_budgets.py` and `tests/workflows/test_audit_and_sizing.py`.

## 5. Integration Verification

- [x] 5.1 Run `mypy --ignore-missing-imports autofixer` and full offline Docker verification (`bash check.sh all`), confirming zero type errors, clean repo hygiene, and all tests passing.

## Workflow follow-up

- Archive the change after review and dry-run backlog verification when instructed by the user.
