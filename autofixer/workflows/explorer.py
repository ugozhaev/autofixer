"""Bounded read-only repository exploration stage for large multi-repo codebases."""
import json
from typing import Any

from ..core.json_utils import digest
from ..core.models import ProjectProfile, Task
from ..core.security import is_forbidden_path, redact_text
from ..llm.router import ModelRouter
from ..vcs.patch import parse_qualified_path
from ..vcs.workspace import MultiRepoWorkspace, path_matches_any

EXPLORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["context", "requested_paths"],
    "properties": {
        "context": {"type": "string"},
        "requested_paths": {"type": "array", "items": {"type": "string"}},
    },
}


class RepoExplorer:
    """Selects a bounded subset of profile-approved files before planning on large repos."""

    def __init__(
        self,
        router: ModelRouter,
        *,
        max_files: int = 20,
        max_total_bytes: int = 200_000,
        inline_threshold_files: int = 12,
    ):
        self.router = router
        self.max_files = max_files
        self.max_total_bytes = max_total_bytes
        self.inline_threshold_files = inline_threshold_files

    def select_files(
        self,
        profile: ProjectProfile,
        workspace: MultiRepoWorkspace,
        task: Task,
        run_id: str,
    ) -> dict[str, dict[str, str]]:
        all_files = workspace.files_by_repo()
        total_count = sum(len(m) for m in all_files.values())
        total_bytes = sum(len(text.encode("utf-8")) for m in all_files.values() for text in m.values())
        if total_count <= self.inline_threshold_files and total_bytes <= self.max_total_bytes:
            return all_files

        tree_paths = workspace.tree_paths()
        body = {
            "task": {"key": task.key, "title": redact_text(task.title), "description": redact_text(task.description)},
            "tree": tree_paths[:500],
            "max_files": self.max_files,
        }
        ctx = digest(body)
        body["context"] = ctx
        prompt = (
            "Select up to max_files relevant <repo_alias>/<path> files from tree to inspect for this task. "
            "Include AGENTS.md or key interfaces if helpful. Return JSON matching schema.\nDATA\n"
            + json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
        )
        def parse(res: Any, _cost: float) -> tuple[bool, dict[str, dict[str, str]]]:
            reply = res.reply
            if reply.get("context") != ctx:
                raise ValueError("stale explorer context hash")

            selected: dict[str, dict[str, str]] = {}
            count = 0
            byte_budget = 0
            for qpath in reply["requested_paths"]:
                if count >= self.max_files:
                    break
                alias, rel = parse_qualified_path(qpath)
                if alias not in profile.repos:
                    raise ValueError(f"explorer requested unknown repo: {alias}")
                repo_cfg = profile.repos[alias]
                if is_forbidden_path(rel) or path_matches_any(rel, repo_cfg.forbidden_paths):
                    raise ValueError(f"explorer requested forbidden path: {qpath}")
                if rel not in all_files.get(alias, {}):
                    continue
                content = all_files[alias][rel]
                size = len(content.encode("utf-8"))
                if byte_budget + size > self.max_total_bytes:
                    continue
                selected.setdefault(alias, {})[rel] = content
                count += 1
                byte_budget += size
            return count > 0, selected

        return self.router.invoke_triage(
            policy=profile.models,
            project_id=profile.id,
            run_id=run_id,
            budget_policy=profile.budgets,
            prompt=prompt,
            schema=EXPLORE_SCHEMA,
            parse=parse,
        )
