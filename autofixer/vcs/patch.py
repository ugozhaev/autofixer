"""Cross-repo patch collection and unified diff generation (path boundaries only, zero content inspection)."""
import difflib
from pathlib import Path
from typing import Iterable

from ..core.models import FileEdit, PatchSet, ProjectProfile, RepoConfig
from ..core.security import is_forbidden_path, is_safe_relative_path
from .workspace import path_matches_any


def parse_qualified_path(qualified: str) -> tuple[str, str]:
    if not isinstance(qualified, str) or "/" not in qualified:
        raise ValueError(f"path must be qualified as <repo_alias>/<path>: {qualified!r}")
    alias, rel = qualified.split("/", 1)
    if not alias or not is_safe_relative_path(rel):
        raise ValueError(f"unsafe qualified path: {qualified!r}")
    return alias, rel


def validate_edit_path(repo: RepoConfig, rel_path: str) -> None:
    """Enforce path safety and forbidden_paths only (never inspect file contents)."""
    if not is_safe_relative_path(rel_path):
        raise ValueError(f"unsafe path: {repo.alias}/{rel_path}")
    if is_forbidden_path(rel_path) or path_matches_any(rel_path, repo.forbidden_paths):
        raise ValueError(f"forbidden edit path: {repo.alias}/{rel_path}")


def apply_edits(
    profile: ProjectProfile,
    originals_by_repo: dict[str, dict[str, str]],
    edits: Iterable[FileEdit],
    *,
    planned_paths: set[str] | None = None,
) -> PatchSet:
    """Apply explicit FileEdits across N repos, returning changed files and unified diff."""
    edit_list = list(edits)
    if not edit_list:
        raise ValueError("patch must contain at least one edit")

    working: dict[str, dict[str, str]] = {}
    changed_by_repo: dict[str, dict[str, str]] = {}

    for edit in edit_list:
        if edit.repo not in profile.repos:
            raise ValueError(f"unknown repository alias in edit: {edit.repo!r}")
        repo_cfg = profile.repos[edit.repo]
        validate_edit_path(repo_cfg, edit.path)
        qualified = f"{edit.repo}/{edit.path}"
        if planned_paths is not None and qualified not in planned_paths:
            raise ValueError(f"unplanned edit path: {qualified}")

        repo_originals = originals_by_repo.get(edit.repo, {})
        repo_work = working.setdefault(edit.repo, dict(repo_originals))

        if edit.old == "":
            if edit.path in repo_work:
                raise ValueError(f"empty old string only allowed for new files: {qualified}")
            if not edit.new:
                raise ValueError(f"new file cannot be empty: {qualified}")
            updated = edit.new
        else:
            if edit.path not in repo_work:
                raise ValueError(f"cannot edit missing file: {qualified}")
            current = repo_work[edit.path]
            if edit.old == edit.new:
                raise ValueError(f"no-op edit rejected: {qualified}")
            if current.count(edit.old) != 1:
                raise ValueError(f"replacement must match exactly once: {qualified}")
            updated = current.replace(edit.old, edit.new, 1)

        repo_work[edit.path] = updated
        changed_by_repo.setdefault(edit.repo, {})[edit.path] = updated

    unified = build_unified_diff(originals_by_repo, changed_by_repo)
    return PatchSet(files_by_repo=changed_by_repo, unified_diff=unified)


def build_unified_diff(
    originals_by_repo: dict[str, dict[str, str]],
    changed_by_repo: dict[str, dict[str, str]],
) -> str:
    chunks: list[str] = []
    for alias in sorted(changed_by_repo):
        orig_map = originals_by_repo.get(alias, {})
        for rel in sorted(changed_by_repo[alias]):
            before = orig_map.get(rel, "").splitlines(keepends=True)
            after = changed_by_repo[alias][rel].splitlines(keepends=True)
            diff = difflib.unified_diff(
                before,
                after,
                fromfile=f"a/{alias}/{rel}",
                tofile=f"b/{alias}/{rel}",
            )
            norm_lines: list[str] = []
            for line in diff:
                if line.endswith("\n"):
                    norm_lines.append(line)
                else:
                    norm_lines.append(line + "\n\\ No newline at end of file\n")
            chunks.append("".join(norm_lines))
    return "".join(chunks)


def collect_patch_from_dir(
    profile: ProjectProfile,
    originals_by_repo: dict[str, dict[str, str]],
    workdir: Path,
) -> PatchSet:
    """Diff an agentic working directory against the baseline without content inspection or file-count caps."""
    changed_by_repo: dict[str, dict[str, str]] = {}
    root = workdir.resolve()

    for alias, repo_cfg in sorted(profile.repos.items()):
        repo_dir = root / alias
        if not repo_dir.is_dir() or repo_dir.is_symlink():
            continue
        orig_map = originals_by_repo.get(alias, {})
        for entry in sorted(repo_dir.rglob("*")):
            if entry.is_symlink() or not entry.is_file():
                continue
            rel = entry.relative_to(repo_dir).as_posix()
            if rel.startswith((".agents/", ".gemini/", ".git/")):
                continue
            raw_bytes = entry.read_bytes()
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if rel in orig_map and orig_map[rel] == text:
                continue
            validate_edit_path(repo_cfg, rel)
            changed_by_repo.setdefault(alias, {})[rel] = text

    if not changed_by_repo:
        raise ValueError("agentic run produced no file edits")

    unified = build_unified_diff(originals_by_repo, changed_by_repo)
    return PatchSet(files_by_repo=changed_by_repo, unified_diff=unified)
