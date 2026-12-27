# Tasks

## 1. Echelon 1: Hosting Open-PR Discovery & Agy MCP Schema Allowlist

- [x] 1.1 Add `OpenPR` dataclass, `list_open_prs`, and `list_pr_files` to `autofixer/vcs/hosting/base.py`, `bitbucket.py`, `forgejo.py`, and `github.py`, plus `collect_open_prs` and `find_open_pr_file_overlaps` helpers (excluding `repair/<key>-*`, redacting text, failing open on errors); verify with unit tests in `tests/vcs/test_hosting_and_runners.py` in Docker.
- [x] 1.2 Allow read-only inspection of `/tmp/.gemini/antigravity-cli/mcp/` (rejecting `..` traversal while keeping `/run`, `/etc/`, `/proc/`, `/sys/`, and other `/tmp/.gemini` paths blocked) in `AgyProvider._is_safe_readonly_command` (`autofixer/llm/providers.py`); verify with unit tests in `tests/llm/test_llm_router_and_vpn.py` in Docker.

## 2. Echelon 2: Open-PR & Sibling-Task Deduplication in Investigation, Plan Review, and Engine

- [x] 2.1 Add `StateStore.list_active_project_tasks(project_id, exclude_task_key=..., limit=25)` in `autofixer/observability/store.py` returning latest compact summaries of active and recently merged tasks for the project; verify with unit tests in `tests/workflows/test_bugfix_engine.py`.
- [x] 2.2 Extend `INVESTIGATE_SCHEMA` and `run_agentic_investigate` (`autofixer/workflows/stages.py`) and `IndependentReviewer.review_plan` (`autofixer/workflows/reviewer.py`) to accept redacted `open_prs` and `related_tasks` and emit optional `covered_by_open_pr` and `duplicate_of_tasks`; verify schema validation and prompt injection boundaries in `tests/workflows/test_bugfix_engine.py`.
- [x] 2.3 Integrate open-PR discovery, `covered_by_open_pr`, `duplicate_of_tasks`, and deterministic file-overlap gating (`open_pr_overlap`) into `BugfixEngine` (`autofixer/workflows/engine.py`) and PR body/sibling comment cross-linking on publication; verify early pause, operator approval override, sibling linking, and PR cross-references in `tests/workflows/test_bugfix_engine.py`.

## 3. Echelon 3: Supervisor & Merge Hook Propagation and Full Verification

- [x] 3.1 Update `SupervisorEngine` (`autofixer/workflows/supervisor.py`) and `merge_post_hook` / CLI wiring (`autofixer/cli.py`) to reconcile `duplicate_of` (comment + move to `review` on primary merge) and `covered_by_open_pr` (poll external PR via `get_pr_status`: move to `review` on merge, return to `todo` on unmerged close/decline); verify with unit tests in `tests/workflows/test_supervisor.py`.
- [x] 3.2 Run full Docker verification (`bash check.sh all`) and `mypy` on all modified files, ensuring repo hygiene and all tests pass green.

## Workflow follow-up

- Archive the completed change automatically via `openspec archive open-pr-and-duplicate-task-dedup --yes` once verification passes.
