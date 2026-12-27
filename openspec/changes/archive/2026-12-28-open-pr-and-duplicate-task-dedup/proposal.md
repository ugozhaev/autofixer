# Proposal

## Why

Autofixer currently evaluates every ticket in isolation against the target repository's accepted base branch and local Git refs containing the literal ticket key. As a result, it misses two high-frequency real-world cases:
1. Another developer has already opened an unmerged Pull/Merge Request that fixes the same bug under a descriptive branch name without the ticket key (and not yet fetched locally).
2. Multiple separate tickets on the same project describe the same underlying bug or share one root cause, causing duplicate investigations, conflicting PRs, and orphaned duplicate cards after a single fix merges.

Additionally, read-only shell filtering in `AgyProvider` currently rejects harmless read-only inspection of generated MCP schema files under `/tmp/.gemini/antigravity-cli/mcp/`, causing spurious Phase 1 rejections.

## What Changes

- **Open PR Discovery on Hosting Providers (`multi-repo-vcs`)**: Add read-only `list_open_prs` and `list_pr_files` methods to Bitbucket, Forgejo/Gitea, and GitHub hosting adapters, plus a fail-open `collect_open_prs` helper that gathers redacted open PR metadata across a project's repositories while excluding the current ticket's own `repair/<key>-*` branches.
- **Open-PR & Sibling-Task Awareness in Investigation and Plan Review (`staged-agentic-execution`)**:
  - Pass redacted open PRs and active/recent sibling tasks for the same project into Phase 1 investigation and independent `plan_review`.
  - Allow Phase 1 to declare `covered_by_open_pr` (pausing cleanly in `awaiting_approval` with a clickable PR link instead of re-implementing) and `duplicate_of_tasks` (linking sibling tickets that share the exact same root cause).
  - Add a deterministic zero-token file-overlap gate before editing/publishing: when planned or produced target files intersect with changed files (`diffstat`) of an open external PR, pause in `awaiting_approval` with the PR link, author, and overlapping file list (operator approval overrides and proceeds).
  - Allow `AgyProvider._is_safe_readonly_command` to inspect generated MCP tool schema files under `/tmp/.gemini/antigravity-cli/mcp/` while keeping `/run`, `/etc/`, `/proc/`, `/sys/`, and other `/tmp/.gemini` paths blocked.
- **Shared-Fix Linking and Post-Merge Propagation (`ticket-staleness-audit`)**:
  - Reuse the existing `task_dependencies` table with two explicit relation reasons: `duplicate_of` (waiting sibling ticket covered by another Autofixer task) and `covered_by_open_pr` (waiting ticket covered by an unmerged external PR).
  - When a primary task opens a PR that covers duplicate sibling tasks, list the covered ticket keys in the PR body and post an idempotent cross-reference comment on each covered sibling ticket.
  - When a primary task's PR merges (via operator-confirmed merge or supervisor merge detection), notify all `duplicate_of` sibling tickets with the merged PR link(s) and transition them to the project's `review` column instead of re-queuing them into `todo`.
  - During supervisor sweeps, check `covered_by_open_pr` external PRs via `get_pr_status`: if merged, comment and transition the waiting ticket to `review`; if closed/declined without merging, comment and return the waiting ticket to `todo` for autonomous execution.

### Out of Scope / Deferred
- Automatic closing of tickets directly into `DONE` without human verification (duplicate/covered tickets move to `review` with PR links, never auto-closed).
- Cross-project duplicate detection across unrelated projects.
- Automatic cherry-picking or pushing commits onto another developer's open PR branch.

## Capabilities

### New Capabilities
<!-- None; all changes extend existing cohesive capabilities. -->

### Modified Capabilities
- `multi-repo-vcs`: Add read-only `list_open_prs` and `list_pr_files` hosting adapter operations and fail-open cross-repo open PR discovery.
- `staged-agentic-execution`: Provide open-PR and sibling-task context to Phase 1 investigation and `plan_review`, add deterministic file-overlap gating against open external PRs, support `covered_by_open_pr` / `duplicate_of_tasks` outputs, and allow read-only inspection of `/tmp/.gemini/antigravity-cli/mcp/` schemas.
- `ticket-staleness-audit`: Track and reconcile `duplicate_of` and `covered_by_open_pr` links via `task_dependencies`, cross-link shared PRs on sibling tickets, and propagate external/primary PR merge or decline outcomes in the supervisor and merge post-hook.

## Impact

- Affected modules:
  - `autofixer/vcs/hosting/` (`base.py`, `bitbucket.py`, `forgejo.py`, `github.py`, `__init__.py`)
  - `autofixer/observability/store.py` (read helper for active/recent project tasks; no destructive schema changes)
  - `autofixer/workflows/` (`stages.py`, `reviewer.py`, `engine.py`, `supervisor.py`)
  - `autofixer/llm/providers.py` (`_is_safe_readonly_command`)
  - `autofixer/cli.py` (wiring `hosting_factory` into `BugfixEngine` and `SupervisorEngine` and updating `merge_post_hook` for `duplicate_of` propagation)
- Tests: unit/integration coverage in `tests/vcs/test_hosting_and_runners.py`, `tests/workflows/test_bugfix_engine.py`, `tests/workflows/test_supervisor.py`, and `tests/llm/test_llm_router_and_vpn.py`.
- Zero changes to target repositories or external profile schemas; 100% backwards-compatible with existing profiles and SQLite databases.
