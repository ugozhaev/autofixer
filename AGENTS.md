# Autofixer: Agent Instructions

## Purpose

`autofixer` is an open-source, universal autonomous multi-repo development and repair platform.
The core contains zero project-specific domain logic, internal URLs, credentials, or hardcoded target layouts. Every target project is connected externally via trusted profiles (`--profile` / `--profiles-dir`).

## Working Guidelines

1. At the start of a session, read `STATE.md`.
2. Do not modify files in external repositories outside this workspace unless explicitly instructed.
3. Keep code in English; communicate concisely with clear verification reports.
4. Run all verification checks inside Docker (`bash check.sh all`), never relying on host Python packages.
5. Keep all project profiles, credentials, VPN configs, and custom oracle plugins strictly outside this public repository (`tests/test_repo_hygiene.py` enforces zero internal URLs or credentials in the repo).
6. Update `STATE.md` (<= 100 lines) after each milestone.
7. After a completed OpenSpec change passes verification (`bash check.sh all` green, all tasks checked), archive it automatically via `openspec archive <name> --yes` without asking for separate confirmation.

## Architecture & Safety Model

- **Two-container isolation:** `autofixer-author` (network/optional VPN or proxy, sanitized `/workspace` copy, no `.git`) and `autofixer-candidate` (strictly `network_mode: none`, no credentials, offline verification only).
- **Trusted external profiles:** Target repositories cannot override operator profiles, allowed edit paths, budgets, or verification gates.
- **Streamlined autonomous workflow:** Single-path agentic `work -> verify -> fix -> review -> publish -> auto_merge` loop with diff-first edit salvage, SQLite patch checkpoints, and a single `worker` model configured globally (`models.toml [defaults]`) and switchable live via Control API / UI / MCP / Telegram (`/model`).
- **Policy-driven publication & auto-merge:** Local branches `repair/<key>-v<version>` are created via Git plumbing (`commit-tree` + `update-ref`) with two-phase multi-repo coordination. PR auto-merge is controlled per project via `autonomy.auto_merge` (`"off"` default in core | `"all"`), gated on green offline `verify`, confirmed independent `review`, conflict-free `git merge-tree`, and optional `require_human_merge_paths`.
- **Self-repair & runtime deployment:** Autonomous self-repair runs on an isolated copy against frozen base checks (`security.py`, `runtime_deploy.py`, `self_repair.py`, `test_repo_hygiene.py`, `check.sh`); opt-in runtime deployment (`[runtime.deploy]`) updates a dedicated clean runtime checkout with smoke-check and automatic rollback on failure.
