# Design

## Context

See `proposal.md` for motivation and real-world failure modes.

Current codebase layout relevant to this change:
- `autofixer/vcs/hosting/` (`base.py`, `bitbucket.py`, `forgejo.py`, `github.py`, `__init__.py`): already handles `open_draft_pr`, `get_pr_status`, `merge_pr`, and `list_review_comments` with `~/.netrc` and env-var auth.
- `autofixer/observability/store.py`: already owns `runs` (including `task_title`, `board_status`, `pr_urls_json`, `status`, `summary`) and `task_dependencies(dep_id, project_id, board_id, blocked_key, blocker_key, reason, status, created_at, unblocked_at)`.
- `autofixer/workflows/stages.py` & `reviewer.py`: own `INVESTIGATE_SCHEMA`, `run_agentic_investigate`, and `IndependentReviewer.review_plan`.
- `autofixer/workflows/engine.py`: orchestrates audit, Phase 1, `plan_review`, Phase 2, verification, post-edit review, and PR publication.
- `autofixer/workflows/supervisor.py` & `autofixer/cli.py`: own post-PR merge detection, dependency unblocking (`unblock_dependents`), and `merge_post_hook`.
- `autofixer/llm/providers.py`: owns `AgyProvider._is_safe_readonly_command`.

## Goals / Non-Goals

**Goals:**
- Detect unmerged external developer PRs covering the same bug or touching the same files before spending Phase 2 edit tokens or opening duplicate PRs.
- Detect duplicate/sibling tickets within the same project so one fix covers all of them and merge notifications propagate cleanly.
- Reuse existing SQLite tables (`runs`, `task_dependencies`, `approvals`) with zero destructive schema migrations.
- Preserve all security invariants (untrusted PR titles/descriptions redacted, no auto-merge, no auto-close to `DONE`, operator override supported via existing approval flow).

**Non-Goals:**
- Mutating or pushing to external developer PR branches.
- Cross-project duplicate clustering across separate profiles.
- Full-text semantic vector search or external database dependencies (keep SQLite + compact bounded context).

## Decisions

### 1. Open PR discovery via hosting API (`list_open_prs` + lazy `list_pr_files`)
- **Decision:** Add `OpenPR` dataclass plus `list_open_prs` and `list_pr_files` to `HostingProvider` (`BitbucketHostingProvider`, `ForgejoHostingProvider`, `GitHubHostingProvider`), and helper `collect_open_prs(profile, hosting_factory, exclude_task_key=...)` in `autofixer/vcs/hosting/base.py`.
- **Rationale:** Local Git checkouts do not fetch arbitrary developer branches, and branch names frequently omit ticket keys. Fetching open PR metadata (1 fast GET per repo with delivery enabled) immediately surfaces all in-flight work; fetching `diffstat` / file lists (`list_pr_files`) is done **lazily** only for repositories actually touched by planned `target_files` or produced `patch.files_by_repo` to keep API calls minimal.
- **Alternative considered:** Running `git fetch --all` on every repo before every task. Rejected because fetching hundreds of stale branches across 10+ repos is slow, risks network stalls, and still lacks PR descriptions/URLs/merge state.

### 2. Two-layer overlap detection (LLM semantic check + deterministic file-overlap gate)
- **Decision:** Combine:
  1. **Semantic check (Phase 1 + `plan_review`):** Pass compact redacted `open_prs` (up to 25 most recent across project repos, description capped at 240 chars) and `related_project_tasks` (up to 25 active/recent project tasks from `StateStore`) into `run_agentic_investigate` and `review_plan`. Extend `INVESTIGATE_SCHEMA` with optional `covered_by_open_pr` (`{repo, number, url, reason}`) and `duplicate_of_tasks` (`list[str]`).
  2. **Deterministic check (0 tokens):** Once `target_files` (from Phase 1) or `patch.files_by_repo` (before publish) is known, call `list_pr_files` for open non-autofixer PRs in the touched repo(s). If exact file paths overlap and operator has not already approved an `open_pr_overlap` override, pause in `awaiting_approval` (`kind="open_pr_overlap"`).
- **Rationale:** Semantic check catches cases where a developer fixes the bug in a neighboring/new file (e.g., adding a paginator class), while the deterministic file-overlap check guarantees zero missed collisions when both touch the exact same file.

### 3. Reuse `task_dependencies` with typed `reason` semantics (no DB migration)
- **Decision:** Reuse `task_dependencies` with explicit `reason` conventions:
  - `reason = "mcp_capability_needed"` (existing): blocker is an internal task; on merge, return blocked task to `profile.tracker.todo` so Autofixer fixes it.
  - `reason = "duplicate_of"` (new): `blocked_key` is a sibling duplicate ticket, `blocker_key` is the primary task key; on primary merge, post comment with merged PR URL(s) and transition `blocked_key` to `profile.tracker.review` (not `todo`, not `DONE`).
  - `reason = "covered_by_open_pr"` (new): `blocked_key` is the waiting ticket, `blocker_key` encodes `pr:<repo_alias>:<number>|<pr_url>` (or stores URL in `blocker_key` prefixed with `pr:<repo_alias>:<number>:`). Let's use `blocker_key = f"pr:{repo_alias}:{pr_number}"` and store the full PR URL in `reason` or a clean structured format: actually `blocker_key = f"pr:{repo_alias}:{pr_number}|{pr_url}"` keeps `dep_id = f"{board_id}:{blocked_key}:{blocker_key}"` unique and `reason = "covered_by_open_pr"` cleanly filterable by `reason == "covered_by_open_pr"`!
- **Rationale:** Zero SQLite schema migrations, full compatibility with existing `StateStore.add_dependency` / `list_dependencies` / `mark_dependency_unblocked`, and clean idempotent deduplication via `dep_id` primary key.

### 4. Supervisor polling for `covered_by_open_pr` + shared merge post-hook
- **Decision:** Extract a small shared helper for unblocking/notifying `duplicate_of` dependents when a primary task merges, used by BOTH `SupervisorEngine` (passive merge detection) and `cli.py`'s `merge_post_hook` (operator-confirmed merge via Control API). Add a sweep block in `SupervisorEngine.run_once` for waiting `covered_by_open_pr` dependencies that calls `hosting.get_pr_status(repo_cfg, pr_url)`:
  - `status.merged == True` -> mark dependency `unblocked`, comment with PR link, transition to `profile.tracker.review`.
  - `status.state in ("closed", "declined", "superseded")` and not `status.merged` -> mark dependency `unblocked`, comment that external PR closed unmerged, transition to `profile.tracker.todo`.
  - `status.state == "open"` -> remain waiting.

### 5. Scoped allowlist for `/tmp/.gemini/antigravity-cli/mcp/` in `AgyProvider`
- **Decision:** In `AgyProvider._is_safe_readonly_command`, allow `/tmp/.gemini/antigravity-cli/mcp` paths (with `..` traversal rejected) while keeping `/tmp/.gemini` blocked for all other subpaths, and keeping `/run`, `/etc/`, `/proc/`, `/sys/` strictly blocked.
- **Rationale:** `agy` writes lazy-loaded MCP tool JSON schemas into `/tmp/.gemini/antigravity-cli/mcp/<server>/` inside the ephemeral container; allowing read-only inspection of those schemas eliminates spurious `plan:rejected` failures without exposing credentials (which live in `/run/agy-auth` and `/run/mcp-config.json`).

## Module Contracts

- `autofixer/vcs/hosting/base.py`:
  - `OpenPR(repo_alias, number, title, source_branch, target_branch, author, updated_at, url, description="", changed_files=())`
  - `HostingProvider.list_open_prs(*, repo_cfg: RepoConfig, limit: int = 30) -> list[OpenPR]`
  - `HostingProvider.list_pr_files(*, repo_cfg: RepoConfig, pr_number: int) -> list[str]`
  - `collect_open_prs(profile: ProjectProfile, hosting_factory: Callable[[str], HostingProvider], *, exclude_task_key: str = "", limit_per_repo: int = 20) -> list[OpenPR]`
  - `find_open_pr_file_overlaps(profile: ProjectProfile, open_prs: list[OpenPR], target_files_by_repo: dict[str, list[str]], hosting_factory: Callable[[str], HostingProvider]) -> list[tuple[OpenPR, list[str]]]`
- `autofixer/observability/store.py`:
  - `StateStore.list_active_project_tasks(project_id: str, *, exclude_task_key: str = "", limit: int = 25) -> list[dict[str, Any]]`
- `autofixer/workflows/stages.py`:
  - `INVESTIGATE_SCHEMA` adds optional `covered_by_open_pr` and `duplicate_of_tasks`.
  - `run_agentic_investigate(..., open_prs=None, related_tasks=None)` injects redacted open PRs and sibling tasks.
- `autofixer/workflows/reviewer.py`:
  - `review_plan(..., open_prs=None, related_tasks=None)` receives the same bounded context.
- `autofixer/workflows/engine.py`:
  - `BugfixEngine.__init__(..., hosting_factory=None, tracker_factory=None)` (or uses existing `hosting_factory` + optional `tracker` passed on `run()`).
  - Handles `covered_by_open_pr`, `duplicate_of_tasks`, deterministic `open_pr_overlap` gate, PR body `Covers related tasks:` section, and sibling cross-link comments on publication.
- `autofixer/workflows/supervisor.py`:
  - `SupervisorEngine.__init__(..., hosting_factory=None)`.
  - Reconciles `duplicate_of` (move to `review` on primary merge) and `covered_by_open_pr` (poll external PR status: `review` on merge, `todo` on unmerged close/decline).

## Risks / Trade-offs

- **[False-positive duplicate detection by LLM]** → Mitigation: when `covered_by_open_pr` or `open_pr_overlap` triggers, the run pauses in `awaiting_approval` (not terminal `already_done`), so the operator can approve an override with one click if the open PR actually solves a different aspect; sibling `duplicate_of` tasks are moved to `review` (never auto-closed to `DONE`).
- **[Extra hosting API calls on multi-repo projects]** → Mitigation: `list_open_prs` is capped (`limit=20`), skips repos without `delivery.provider`/`delivery.repo`, runs once per task, and `list_pr_files` runs lazily only for repos actually touched by planned/candidate edits; all errors fail open.
- **[Untrusted PR titles/descriptions as prompt-injection vector]** → Mitigation: redact and truncate all external PR fields (`title[:160]`, `description[:240]`), wrap inside the `DATA` JSON payload explicitly labeled as untrusted data, and keep independent `plan_review` + deterministic edit/secret gates active.
