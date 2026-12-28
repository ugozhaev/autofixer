"""Cross-repo patch validation, exact unique-context edits, and unified diff generation."""
import difflib
from pathlib import Path
from typing import Iterable

from ..core.models import FileEdit, PatchSet, ProjectProfile, RepoConfig
from ..core.security import is_forbidden_path, is_safe_relative_path, is_test_path, validate_source_text
from .workspace import path_matches_any


def parse_qualified_path(qualified: str) -> tuple[str, str]:
    if not isinstance(qualified, str) or "/" not in qualified:
        raise ValueError(f"path must be qualified as <repo_alias>/<path>: {qualified!r}")
    alias, rel = qualified.split("/", 1)
    if not alias or not is_safe_relative_path(rel):
        raise ValueError(f"unsafe qualified path: {qualified!r}")
    return alias, rel


def validate_edit_path(repo: RepoConfig, rel_path: str) -> None:
    if not is_safe_relative_path(rel_path):
        raise ValueError(f"unsafe path: {repo.alias}/{rel_path}")
    if is_forbidden_path(rel_path) or path_matches_any(rel_path, repo.forbidden_paths):
        raise ValueError(f"forbidden edit path: {repo.alias}/{rel_path}")
    if not path_matches_any(rel_path, repo.edit_paths):
        raise ValueError(f"path outside edit_paths allowlist: {repo.alias}/{rel_path}")


def apply_edits(
    profile: ProjectProfile,
    originals_by_repo: dict[str, dict[str, str]],
    edits: Iterable[FileEdit],
    *,
    planned_paths: set[str] | None = None,
) -> PatchSet:
    """Validate and apply edits across N repos, returning changed files and unified diff."""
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

        if len(updated.encode("utf-8")) > repo_cfg.max_file_bytes:
            raise ValueError(f"edited file exceeds max_file_bytes: {qualified}")
        validate_source_text(updated, allow_test_literals=is_test_path(edit.path), context_path=qualified)

        repo_work[edit.path] = updated
        changed_by_repo.setdefault(edit.repo, {})[edit.path] = updated

    for alias, files in changed_by_repo.items():
        if len(files) > profile.repos[alias].max_changed_files:
            raise ValueError(f"repo {alias} exceeds max_changed_files ({profile.repos[alias].max_changed_files})")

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
            chunks.append("".join(diff))
    return "".join(chunks)


def collect_patch_from_dir(
    profile: ProjectProfile,
    originals_by_repo: dict[str, dict[str, str]],
    workdir: Path,
) -> PatchSet:
    """Diff an agentic working directory against the sanitized baseline with strict host-side policy checks."""
    changed_by_repo: dict[str, dict[str, str]] = {}
    root = workdir.resolve()

    for alias, repo_cfg in sorted(profile.repos.items()):
        repo_dir = root / alias
        if not repo_dir.is_dir() or repo_dir.is_symlink():
            continue
        orig_map = originals_by_repo.get(alias, {})
        seen_rels: set[str] = set()
        for entry in sorted(repo_dir.rglob("*")):
            if entry.is_symlink():
                raise ValueError(f"symlink created in workspace rejected: {alias}/{entry.relative_to(repo_dir)}")
            if not entry.is_file():
                continue
            rel = entry.relative_to(repo_dir).as_posix()
            # Ignore dotfiles created by agent tooling if outside repo paths
            if rel.startswith(".agents/") or rel.startswith(".gemini/"):
                continue
            seen_rels.add(rel)
            raw_bytes = entry.read_bytes()
            if len(raw_bytes) > repo_cfg.max_file_bytes:
                if rel in orig_map and orig_map[rel].encode("utf-8") == raw_bytes:
                    continue
                raise ValueError(f"edited file exceeds max_file_bytes: {alias}/{rel}")
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"non-UTF-8 file created in workspace: {alias}/{rel}") from exc
            if rel in orig_map and orig_map[rel] == text:
                continue
            validate_edit_path(repo_cfg, rel)
            validate_source_text(text, allow_test_literals=is_test_path(rel), context_path=f"{alias}/{rel}")
            changed_by_repo.setdefault(alias, {})[rel] = text

        for orig_rel in orig_map:
            if orig_rel not in seen_rels:
                raise ValueError(f"file deletion rejected by patch policy: {alias}/{orig_rel}")

        if alias in changed_by_repo and len(changed_by_repo[alias]) > repo_cfg.max_changed_files:
            raise ValueError(
                f"repo {alias} exceeds max_changed_files ({repo_cfg.max_changed_files})"
            )

    if not changed_by_repo:
        raise ValueError("agentic run produced no file edits")

    unified = build_unified_diff(originals_by_repo, changed_by_repo)
    return PatchSet(files_by_repo=changed_by_repo, unified_diff=unified)
