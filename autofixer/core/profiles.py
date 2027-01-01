"""Trusted external multi-repo project profile loader and validator."""
from pathlib import Path
import re
import tomllib
from typing import Any

from .models import (
    AutonomyPolicy,
    BacklogPolicy,
    BudgetPolicy,
    CrossRepoConfig,
    DeliveryPolicy,
    McpServerConfig,
    ModelPolicy,
    ProjectProfile,
    RepoConfig,
    RunnerConfig,
    SprintPolicy,
    TrackerConfig,
)
from .security import is_safe_relative_path

PROFILE_SCHEMA_VERSION = 1
ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
BRANCH_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}")
VALID_TRACKER_TYPES = frozenset({"vibe", "github", "forgejo", "memory", "local"})
VALID_RUNNER_KINDS = frozenset({"docker"})
VALID_DELIVERY_MODES = frozenset({"local_only", "draft_pr"})
VALID_DELIVERY_PROVIDERS = frozenset({"", "github", "forgejo", "bitbucket"})
VALID_PROJECT_MODES = frozenset({"standard", "self_repair"})
VALID_AUTO_MERGE_MODES = frozenset({"off", "safe", "all"})


def _check_glob_list(
    values: Any,
    field_name: str,
    *,
    allow_empty: bool = False,
    allow_git: bool = False,
) -> tuple[str, ...]:
    if not isinstance(values, list) or (not allow_empty and not values):
        raise ValueError(f"{field_name} must be a non-empty list of path patterns")
    result: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"unsafe path pattern in {field_name}: {item!r}")
        stripped = item.strip()
        if allow_git and stripped.startswith(".git"):
            if ".." in Path(stripped).parts or "\\" in stripped or stripped.startswith("/"):
                raise ValueError(f"unsafe path pattern in {field_name}: {item!r}")
        elif not is_safe_relative_path(stripped):
            raise ValueError(f"unsafe path pattern in {field_name}: {item!r}")
        result.append(stripped)
    return tuple(result)


def _check_positive_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _check_positive_number(value: Any, name: str) -> float:
    if type(value) not in (int, float) or value <= 0:
        raise ValueError(f"{name} must be a positive number")
    return float(value)


def validate_profile_dict(raw: dict[str, Any], *, source_path: Path | None = None) -> ProjectProfile:
    if not isinstance(raw, dict):
        raise ValueError("profile must be a TOML table")
    if raw.get("schema_version") != PROFILE_SCHEMA_VERSION:
        raise ValueError(f"unsupported profile schema_version: {raw.get('schema_version')!r}")

    proj = raw.get("project")
    if not isinstance(proj, dict):
        raise ValueError("missing [project] table")
    project_id = proj.get("id")
    if not isinstance(project_id, str) or not ID_RE.fullmatch(project_id):
        raise ValueError(f"invalid project.id: {project_id!r}")
    mode = proj.get("mode", "standard")
    if mode not in VALID_PROJECT_MODES:
        raise ValueError(f"invalid project.mode: {mode!r}")
    max_concurrency = _check_positive_int(proj.get("max_concurrency", 1), "project.max_concurrency")

    aut_raw = proj.get("autonomy", {})
    if not isinstance(aut_raw, dict):
        raise ValueError("project.autonomy must be a table")
    auto_merge_mode = str(aut_raw.get("auto_merge", "off")).strip() or "off"
    if auto_merge_mode not in VALID_AUTO_MERGE_MODES:
        raise ValueError(f"invalid project.autonomy.auto_merge: {auto_merge_mode!r}")
    req_human_paths = _check_glob_list(
        aut_raw.get("require_human_merge_paths", []),
        "project.autonomy.require_human_merge_paths",
        allow_empty=True,
    )
    raw_forbidden_topics = aut_raw.get("forbidden_topics", [])
    if not isinstance(raw_forbidden_topics, list) or any(
        not isinstance(x, str) or not x.strip() for x in raw_forbidden_topics
    ):
        raise ValueError("project.autonomy.forbidden_topics must be a list of non-empty strings")
    forbidden_topics = tuple(dict.fromkeys(x.strip().lower() for x in raw_forbidden_topics))

    raw_stage_cmd = aut_raw.get("stage_verify_cmd", "")
    if not isinstance(raw_stage_cmd, str):
        raise ValueError("project.autonomy.stage_verify_cmd must be a string")
    stage_verify_timeout_s = _check_positive_int(
        aut_raw.get("stage_verify_timeout_s", 300),
        "project.autonomy.stage_verify_timeout_s",
    )
    if stage_verify_timeout_s > 1800:
        raise ValueError("project.autonomy.stage_verify_timeout_s must be <= 1800")

    raw_post_cmd = aut_raw.get("post_merge_check_cmd", "")
    if not isinstance(raw_post_cmd, str):
        raise ValueError("project.autonomy.post_merge_check_cmd must be a string")
    raw_delays = aut_raw.get("post_merge_check_delays_min", [15, 60])
    if not isinstance(raw_delays, list) or not raw_delays:
        raise ValueError("project.autonomy.post_merge_check_delays_min must be a non-empty list of positive ints")
    parsed_delays = tuple(
        sorted(
            {
                _check_positive_int(d, "project.autonomy.post_merge_check_delays_min")
                for d in raw_delays
            }
        )
    )
    auto_revert_fail = aut_raw.get("auto_revert_on_post_merge_failure", True)
    if not isinstance(auto_revert_fail, bool):
        raise ValueError("project.autonomy.auto_revert_on_post_merge_failure must be a boolean")
    quiet_auto_merge = aut_raw.get("quiet_auto_merge_notifications", False)
    if not isinstance(quiet_auto_merge, bool):
        raise ValueError("project.autonomy.quiet_auto_merge_notifications must be a boolean")

    ui_path_patterns = _check_glob_list(
        aut_raw.get("ui_path_patterns", []),
        "project.autonomy.ui_path_patterns",
        allow_empty=True,
    )
    raw_ui_stage_cmd = aut_raw.get("ui_stage_verify_cmd", "")
    if not isinstance(raw_ui_stage_cmd, str):
        raise ValueError("project.autonomy.ui_stage_verify_cmd must be a string")
    raw_ui_post_cmd = aut_raw.get("ui_post_merge_cmd", "")
    if not isinstance(raw_ui_post_cmd, str):
        raise ValueError("project.autonomy.ui_post_merge_cmd must be a string")
    ui_verify_timeout_s = _check_positive_int(
        aut_raw.get("ui_verify_timeout_s", 180),
        "project.autonomy.ui_verify_timeout_s",
    )
    if ui_verify_timeout_s > 600:
        raise ValueError("project.autonomy.ui_verify_timeout_s must be <= 600")
    ui_post_merge_delay_min = _check_positive_int(
        aut_raw.get("ui_post_merge_delay_min", 10),
        "project.autonomy.ui_post_merge_delay_min",
    )
    ui_post_merge_always = aut_raw.get("ui_post_merge_always", False)
    if not isinstance(ui_post_merge_always, bool):
        raise ValueError("project.autonomy.ui_post_merge_always must be a boolean")
    ui_post_merge_hard_gate = aut_raw.get("ui_post_merge_hard_gate", False)
    if not isinstance(ui_post_merge_hard_gate, bool):
        raise ValueError("project.autonomy.ui_post_merge_hard_gate must be a boolean")

    autonomy = AutonomyPolicy(
        auto_merge=auto_merge_mode,  # type: ignore[arg-type]
        require_human_merge_paths=req_human_paths,
        forbidden_topics=forbidden_topics,
        stage_verify_cmd=raw_stage_cmd.strip(),
        stage_verify_timeout_s=stage_verify_timeout_s,
        post_merge_check_cmd=raw_post_cmd.strip(),
        post_merge_check_delays_min=parsed_delays,
        auto_revert_on_post_merge_failure=auto_revert_fail,
        quiet_auto_merge_notifications=quiet_auto_merge,
        report_language=str(aut_raw.get("report_language", "")).strip(),
        ui_path_patterns=ui_path_patterns,
        ui_stage_verify_cmd=raw_ui_stage_cmd.strip(),
        ui_post_merge_cmd=raw_ui_post_cmd.strip(),
        ui_verify_timeout_s=ui_verify_timeout_s,
        ui_post_merge_delay_min=ui_post_merge_delay_min,
        ui_post_merge_always=ui_post_merge_always,
        ui_post_merge_hard_gate=ui_post_merge_hard_gate,
    )

    def _parse_context_paths(raw_list: Any, field_name: str) -> tuple[str, ...]:
        if raw_list is None:
            return ()
        if isinstance(raw_list, str):
            raw_list = [raw_list] if raw_list.strip() else []
        if not isinstance(raw_list, list) or any(not isinstance(x, str) or not x.strip() for x in raw_list):
            raise ValueError(f"{field_name} must be a list of non-empty path strings")
        out_paths: list[str] = []
        for item in raw_list:
            expanded = Path(item.strip()).expanduser()
            if not expanded.is_absolute() and source_path is not None:
                expanded = source_path.parent / expanded
            out_paths.append(str(expanded))
        return tuple(out_paths)

    instructions = _parse_context_paths(proj.get("instructions"), "project.instructions")
    skills = _parse_context_paths(proj.get("skills"), "project.skills")

    def _parse_tracker_table(tr_tbl: dict[str, Any]) -> TrackerConfig:
        if not isinstance(tr_tbl, dict):
            raise ValueError("tracker entry must be a table")
        tracker_type = tr_tbl.get("type")
        if tracker_type not in VALID_TRACKER_TYPES:
            raise ValueError(f"unsupported tracker.type: {tracker_type!r}")
        board_id = tr_tbl.get("board_id") or (f"local-{project_id}" if tracker_type == "local" else None)
        if not isinstance(board_id, str) or not ID_RE.fullmatch(board_id):
            raise ValueError(f"invalid tracker.board_id: {board_id!r}")
        todo = str(tr_tbl.get("todo", "TO DO")).strip()
        progress = str(tr_tbl.get("progress", "IN PROGRESS")).strip()
        review = str(tr_tbl.get("review", "CODE REVIEW")).strip()
        rework = str(tr_tbl.get("rework", "REWORK")).strip()
        default_done = "closed" if tracker_type in ("github", "forgejo") else "DONE"
        done = str(tr_tbl.get("done", default_done)).strip()
        if len({todo, progress, review, rework}) != 4 or not all((todo, progress, review, rework)):
            raise ValueError("tracker columns todo, progress, review, rework must be 4 distinct non-empty strings")
        if not done:
            raise ValueError("tracker.done column must be a non-empty string")
        if done in {todo, progress, review, rework}:
            raise ValueError("tracker.done column must be distinct from todo, progress, review, rework")
        return TrackerConfig(
            board_id=board_id,
            type=tracker_type,
            endpoint=str(tr_tbl.get("endpoint", "")).strip(),
            repo=str(tr_tbl.get("repo", "")).strip(),
            project=str(tr_tbl.get("project", "")).strip(),
            team=str(tr_tbl.get("team", "")).strip(),
            create_team=str(tr_tbl.get("create_team", "")).strip(),
            assignee=str(tr_tbl.get("assignee", "")).strip(),
            labels=tuple(str(x).strip() for x in tr_tbl.get("labels", []) if str(x).strip()),
            task_types=tuple(str(x).strip() for x in tr_tbl.get("task_types", []) if str(x).strip()),
            todo=todo,
            progress=progress,
            review=review,
            rework=rework,
            done=done,
            poll_interval_s=_check_positive_int(tr_tbl.get("poll_interval_s", 60), "tracker.poll_interval_s"),
            token_env=str(tr_tbl.get("token_env", "")).strip(),
        )

    parsed_trackers: list[TrackerConfig] = []
    seen_boards: set[str] = set()
    tr = raw.get("tracker")
    if tr is not None:
        if not isinstance(tr, dict):
            raise ValueError("missing [tracker] table")
        primary_t = _parse_tracker_table(tr)
        parsed_trackers.append(primary_t)
        seen_boards.add(primary_t.board_id)

    raw_trackers = raw.get("trackers")
    if raw_trackers is not None:
        if not isinstance(raw_trackers, list) or not raw_trackers:
            raise ValueError("[[trackers]] must be a non-empty array of tables")
        for extra_tr in raw_trackers:
            cfg_t = _parse_tracker_table(extra_tr)
            if cfg_t.board_id in seen_boards:
                raise ValueError(f"duplicate tracker board_id in profile: {cfg_t.board_id!r}")
            seen_boards.add(cfg_t.board_id)
            parsed_trackers.append(cfg_t)

    if not parsed_trackers:
        parsed_trackers.append(
            TrackerConfig(
                board_id=f"local-{project_id}",
                type="local",
            )
        )
    tracker = parsed_trackers[0]
    trackers_tuple = tuple(parsed_trackers)

    repos_raw = raw.get("repos")
    if not isinstance(repos_raw, dict) or not repos_raw:
        raise ValueError("profile must define at least one [repos.<alias>] table")
    repos: dict[str, RepoConfig] = {}
    for alias, cfg in repos_raw.items():
        if not isinstance(alias, str) or not ID_RE.fullmatch(alias):
            raise ValueError(f"invalid repository alias: {alias!r}")
        if not isinstance(cfg, dict):
            raise ValueError(f"repos.{alias} must be a table")
        raw_path = cfg.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"repos.{alias}.path is required")
        base = cfg.get("base", "main")
        if not isinstance(base, str) or not BRANCH_RE.fullmatch(base) or ".." in base:
            raise ValueError(f"invalid repos.{alias}.base: {base!r}")
        read_paths = _check_glob_list(cfg.get("read_paths", ["**"]), f"repos.{alias}.read_paths")
        forbidden_paths = _check_glob_list(
            cfg.get("forbidden_paths", [".git/**", ".env*", "secrets/**"]),
            f"repos.{alias}.forbidden_paths",
            allow_empty=True,
            allow_git=True,
        )
        verify_raw = cfg.get("verify_commands", [])
        if not isinstance(verify_raw, list) or any(not isinstance(c, str) or not c.strip() for c in verify_raw):
            raise ValueError(f"repos.{alias}.verify_commands must be a list of non-empty strings")

        deliv_raw = cfg.get("delivery", {})
        if not isinstance(deliv_raw, dict):
            raise ValueError(f"repos.{alias}.delivery must be a table")
        deliv_mode = deliv_raw.get("mode", "local_only")
        if deliv_mode not in VALID_DELIVERY_MODES:
            raise ValueError(f"invalid delivery.mode: {deliv_mode!r}")
        deliv_provider = str(deliv_raw.get("provider", "")).strip()
        if deliv_provider not in VALID_DELIVERY_PROVIDERS:
            raise ValueError(f"invalid delivery.provider: {deliv_provider!r}")
        if deliv_mode == "draft_pr" and not deliv_provider:
            raise ValueError(f"repos.{alias}.delivery.provider is required for draft_pr")
        delivery = DeliveryPolicy(
            mode=deliv_mode,
            provider=deliv_provider,
            remote=str(deliv_raw.get("remote", "origin")).strip() or "origin",
            repo=str(deliv_raw.get("repo", "")).strip(),
            target_branch=str(deliv_raw.get("target_branch", "")).strip(),
            merge_order=int(deliv_raw.get("merge_order", 0)),
            endpoint=str(deliv_raw.get("endpoint", "")).strip(),
            token_env=str(deliv_raw.get("token_env", "")).strip(),
        )
        repos[alias] = RepoConfig(
            alias=alias,
            path=Path(raw_path).expanduser(),
            base=base,
            read_paths=read_paths,
            forbidden_paths=forbidden_paths,
            candidate_image=str(cfg.get("candidate_image", "python:3.13-bookworm")).strip(),
            verify_commands=tuple(c.strip() for c in verify_raw),
            repro_command=str(cfg.get("repro_command", "")).strip(),
            runtime_hint=str(cfg.get("runtime_hint", "")).strip(),
            delivery=delivery,
        )

    cr_raw = raw.get("cross_repo", {})
    if not isinstance(cr_raw, dict):
        raise ValueError("cross_repo must be a table")
    merge_order = tuple(cr_raw.get("merge_order", []))
    for alias in merge_order:
        if alias not in repos:
            raise ValueError(f"cross_repo.merge_order references unknown repo alias: {alias!r}")
    cross_repo = CrossRepoConfig(
        merge_order=merge_order,
        integration_command=str(cr_raw.get("integration_command", "")).strip(),
        candidate_image=str(cr_raw.get("candidate_image", "python:3.13-bookworm")).strip(),
    )

    run_raw = raw.get("runner", {})
    if not isinstance(run_raw, dict):
        raise ValueError("runner must be a table")
    runner_kind = run_raw.get("kind", "docker")
    if runner_kind not in VALID_RUNNER_KINDS:
        raise ValueError(f"invalid runner.kind: {runner_kind!r}")
    runner = RunnerConfig(
        kind=runner_kind,
        timeout_s=_check_positive_int(run_raw.get("timeout_s", 120), "runner.timeout_s"),
    )

    mod_raw = raw.get("models", {})
    if not isinstance(mod_raw, dict):
        raise ValueError("models must be a table")
    raw_worker_fb = mod_raw.get("worker_fallback", [])
    if isinstance(raw_worker_fb, str):
        worker_fallback = (raw_worker_fb.strip(),) if raw_worker_fb.strip() else ()
    elif isinstance(raw_worker_fb, list) and all(isinstance(x, str) and x.strip() for x in raw_worker_fb):
        worker_fallback = tuple(x.strip() for x in raw_worker_fb)
    else:
        raise ValueError("models.worker_fallback must be a tier name or list of tier names")
    raw_rev_fb = mod_raw.get("reviewer_fallback", [])
    if isinstance(raw_rev_fb, str):
        reviewer_fallback = (raw_rev_fb.strip(),) if raw_rev_fb.strip() else ()
    elif isinstance(raw_rev_fb, list) and all(isinstance(x, str) and x.strip() for x in raw_rev_fb):
        reviewer_fallback = tuple(x.strip() for x in raw_rev_fb)
    else:
        raise ValueError("models.reviewer_fallback must be a tier name or list of tier names")
    raw_auth_paths = mod_raw.get("auth_paths", {})
    if not isinstance(raw_auth_paths, dict):
        raise ValueError("models.auth_paths must be a table mapping provider or tier names to auth paths")
    parsed_auth_paths: list[tuple[str, str]] = []
    for key, val in sorted(raw_auth_paths.items()):
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"models.auth_paths key must be a non-empty string: {key!r}")
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"models.auth_paths[{key!r}] must be a non-empty path string")
        expanded = Path(val.strip()).expanduser()
        if not expanded.is_absolute() and source_path is not None:
            expanded = source_path.parent / expanded
        parsed_auth_paths.append((key.strip(), str(expanded)))
    models = ModelPolicy(
        worker=str(mod_raw.get("worker", "")).strip(),
        worker_fallback=worker_fallback,
        reviewer=str(mod_raw.get("reviewer", "")).strip(),
        reviewer_fallback=reviewer_fallback,
        fast=str(mod_raw.get("fast", "")).strip(),
        max_attempts=_check_positive_int(mod_raw.get("max_attempts", 3), "models.max_attempts"),
        auth_paths=tuple(parsed_auth_paths),
    )

    bud_raw = raw.get("budgets", {})
    if not isinstance(bud_raw, dict):
        raise ValueError("budgets must be a table")
    budgets = BudgetPolicy(
        max_tokens_per_task=_check_positive_int(bud_raw.get("max_tokens_per_task", 200_000), "budgets.max_tokens_per_task"),
        max_cost_usd_per_task=_check_positive_number(bud_raw.get("max_cost_usd_per_task", 5.0), "budgets.max_cost_usd_per_task"),
        daily_tokens=_check_positive_int(bud_raw.get("daily_tokens", 2_000_000), "budgets.daily_tokens"),
        daily_cost_usd=_check_positive_number(bud_raw.get("daily_cost_usd", 40.0), "budgets.daily_cost_usd"),
    )

    bl_raw = raw.get("backlog", {})
    if not isinstance(bl_raw, dict):
        raise ValueError("backlog must be a table")
    skip_types_raw = bl_raw.get("skip_task_types", ["Epic"])
    if not isinstance(skip_types_raw, list) or any(not isinstance(x, str) or not x.strip() for x in skip_types_raw):
        raise ValueError("backlog.skip_task_types must be a list of non-empty strings")
    backlog = BacklogPolicy(
        stale_after_days=_check_positive_int(bl_raw.get("stale_after_days", 14), "backlog.stale_after_days"),
        skip_task_types=tuple(x.strip() for x in skip_types_raw),
    )

    sp_raw = raw.get("sprint", {})
    if not isinstance(sp_raw, dict):
        raise ValueError("sprint must be a table")
    min_active = _check_positive_int(sp_raw.get("min_active_tasks", 5), "sprint.min_active_tasks")
    max_active = _check_positive_int(sp_raw.get("max_active_tasks", 10), "sprint.max_active_tasks")
    if min_active > max_active:
        raise ValueError("sprint.min_active_tasks must be <= sprint.max_active_tasks")
    sprint = SprintPolicy(
        use_active_sprint=bool(sp_raw.get("use_active_sprint", False)),
        refill_enabled=bool(sp_raw.get("refill_enabled", False)),
        min_active_tasks=min_active,
        max_active_tasks=max_active,
        stalled_hours=_check_positive_int(sp_raw.get("stalled_hours", 24), "sprint.stalled_hours"),
        digest_chat_id=str(sp_raw.get("digest_chat_id", "")).strip(),
    )

    raw_mcp = raw.get("mcp_servers", [])
    if not isinstance(raw_mcp, list):
        raise ValueError("mcp_servers must be an array of tables")
    mcp_servers: list[McpServerConfig] = []
    seen_mcp: set[str] = set()
    for entry in raw_mcp:
        if not isinstance(entry, dict):
            raise ValueError("each [[mcp_servers]] entry must be a table")
        mname = str(entry.get("name", "")).strip()
        if not mname or not ID_RE.fullmatch(mname) or mname in seen_mcp:
            raise ValueError(f"invalid or duplicate mcp_servers.name: {mname!r}")
        seen_mcp.add(mname)
        murl = str(entry.get("url", "")).strip()
        if not (murl.startswith("https://") or murl.startswith("http://")):
            raise ValueError(f"mcp_servers.{mname}.url must be http(s):// URL")
        raw_tools = entry.get("allowed_tools", [])
        if (
            not isinstance(raw_tools, list)
            or not raw_tools
            or not all(isinstance(t, str) and t.strip() and "*" not in t for t in raw_tools)
        ):
            raise ValueError(
                f"mcp_servers.{mname}.allowed_tools must be a non-empty list of explicit tool names without wildcards"
            )
        mcp_servers.append(
            McpServerConfig(
                name=mname,
                url=murl,
                auth_env=str(entry.get("auth_env", "")).strip(),
                auth_json_path=str(entry.get("auth_json_path", "")).strip(),
                auth_json_field=str(entry.get("auth_json_field", "access_token")).strip() or "access_token",
                allowed_tools=tuple(t.strip() for t in raw_tools),
                timeout_s=_check_positive_int(entry.get("timeout_s", 30), f"mcp_servers.{mname}.timeout_s"),
            )
        )

    return ProjectProfile(
        id=project_id,
        repos=repos,
        tracker=tracker,
        trackers=trackers_tuple,
        mode=mode,
        max_concurrency=max_concurrency,
        autonomy=autonomy,
        cross_repo=cross_repo,
        runner=runner,
        models=models,
        budgets=budgets,
        backlog=backlog,
        sprint=sprint,
        mcp_servers=tuple(mcp_servers),
        instructions=instructions,
        skills=skills,
        source_path=source_path,
    )


def load_profile(path: Path, *, repo_overrides: dict[str, Path] | None = None) -> ProjectProfile:
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"trusted profile file required (no symlinks): {target}")
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    if repo_overrides:
        repos_raw = dict(raw.get("repos") or {})
        for alias, override_path in repo_overrides.items():
            if alias not in repos_raw:
                raise ValueError(f"unknown repo alias in override: {alias}")
            repos_raw[alias] = dict(repos_raw[alias], path=str(override_path))
        raw = dict(raw, repos=repos_raw)
    profile = validate_profile_dict(raw, source_path=target.resolve())
    # Ensure profile itself is not located inside any target repository root.
    resolved_profile = target.resolve()
    for repo in profile.repos.values():
        resolved_repo = repo.path.resolve()
        if resolved_profile.is_relative_to(resolved_repo):
            raise ValueError(f"profile {resolved_profile} must live outside target repository {resolved_repo}")
    return profile


def load_profiles_dir(directory: Path) -> list[ProjectProfile]:
    folder = Path(directory)
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"trusted profiles directory required: {folder}")
    candidates: list[Path] = []
    for entry in sorted(folder.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            raise ValueError(f"symlink not allowed in trusted profiles directory: {entry}")
        if entry.is_file() and entry.suffix == ".toml":
            if entry.name == "channels.toml":
                continue
            candidates.append(entry)
        elif entry.is_dir():
            for child in sorted(entry.iterdir()):
                if child.name.startswith("."):
                    continue
                if child.is_symlink():
                    raise ValueError(f"symlink not allowed in trusted profiles contour: {child}")
                if child.is_file() and child.suffix == ".toml" and child.name != "channels.toml":
                    candidates.append(child)
    profiles: list[ProjectProfile] = []
    seen_ids: set[str] = set()
    for path in candidates:
        profile = load_profile(path)
        if profile.id in seen_ids:
            raise ValueError(f"duplicate project id across profiles: {profile.id}")
        seen_ids.add(profile.id)
        profiles.append(profile)
    return profiles


def profile_json_schema() -> dict[str, Any]:
    """Export JSON Schema for external editors and CLI validation."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Autofixer Project Profile",
        "type": "object",
        "required": ["schema_version", "project", "tracker", "repos"],
        "properties": {
            "schema_version": {"type": "integer", "const": PROFILE_SCHEMA_VERSION},
            "project": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "string", "pattern": ID_RE.pattern},
                    "mode": {"type": "string", "enum": sorted(VALID_PROJECT_MODES)},
                    "max_concurrency": {"type": "integer", "minimum": 1},
                },
            },
            "tracker": {
                "type": "object",
                "required": ["board_id", "type"],
                "properties": {
                    "board_id": {"type": "string", "pattern": ID_RE.pattern},
                    "type": {"type": "string", "enum": sorted(VALID_TRACKER_TYPES)},
                    "done": {"type": "string", "minLength": 1},
                    "poll_interval_s": {"type": "integer", "minimum": 1},
                },
            },
            "repos": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "base": {"type": "string", "pattern": BRANCH_RE.pattern},
                        "read_paths": {"type": "array", "items": {"type": "string"}},
                        "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                        "verify_commands": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
            "runner": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": sorted(VALID_RUNNER_KINDS)},
                },
            },
            "budgets": {
                "type": "object",
                "properties": {
                    "max_tokens_per_task": {"type": "integer", "minimum": 1},
                    "max_cost_usd_per_task": {"type": "number", "exclusiveMinimum": 0},
                    "daily_tokens": {"type": "integer", "minimum": 1},
                    "daily_cost_usd": {"type": "number", "exclusiveMinimum": 0},
                },
            },
        },
    }
