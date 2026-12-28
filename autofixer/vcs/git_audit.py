"""Zero-token read-only Git history and branch evidence collector for ticket staleness audits."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from typing import Any

from ..core.models import ProjectProfile, Task
from ..core.security import redact_text
from .workspace import git_run, resolve_base_ref


@dataclass(frozen=True)
class GitAuditEvidence:
    has_post_creation_commits: bool
    active_dev_branches: tuple[str, ...]
    autofixer_branches: tuple[str, ...]
    key_commits: tuple[dict[str, str], ...]
    recent_commits: tuple[dict[str, Any], ...]
    touched_paths: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_post_creation_commits": self.has_post_creation_commits,
            "active_dev_branches": list(self.active_dev_branches),
            "autofixer_branches": list(self.autofixer_branches),
            "key_commits": list(self.key_commits),
            "recent_commits": list(self.recent_commits),
            "touched_paths": list(self.touched_paths),
        }


def _parse_iso_dt(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _safe_git_lines(repo_root: Path, *args: str) -> list[str]:
    try:
        out = git_run(repo_root, *args).decode("utf-8", errors="replace")
        return [line for line in out.splitlines() if line.strip()]
    except subprocess.SubprocessError:
        return []


def _parse_log_with_files(repo_root: Path, revision: str, since: str, max_count: int) -> tuple[list[dict[str, Any]], set[str]]:
    args = ["log", revision, f"--max-count={max_count}", "--pretty=format:COMMIT%x1f%h%x1f%aI%x1f%s", "--name-only"]
    if since:
        args.insert(2, f"--since={since}")
    lines = _safe_git_lines(repo_root, *args)
    commits: list[dict[str, Any]] = []
    touched: set[str] = set()
    current: dict[str, Any] | None = None
    for line in lines:
        if line.startswith("COMMIT\x1f"):
            parts = line.split("\x1f", 3)
            if len(parts) == 4:
                current = {
                    "sha": parts[1],
                    "date": parts[2],
                    "subject": redact_text(parts[3])[:160],
                    "files": [],
                }
                commits.append(current)
        elif current is not None:
            rel = line.strip()
            if rel:
                current["files"].append(rel)
                touched.add(rel)
    return commits, touched


def collect_git_evidence(
    profile: ProjectProfile,
    task: Task,
    bases: dict[str, str],
    *,
    max_recent: int = 30,
) -> GitAuditEvidence:
    """Inspect all repos in a project read-only without LLM tokens or repository mutations."""
    key_lower = task.key.strip().lower()
    active_dev_branches: list[str] = []
    autofixer_branches: list[str] = []
    key_commits: list[dict[str, str]] = []
    recent_commits: list[dict[str, Any]] = []
    touched_paths: set[str] = set()

    task_created_dt = _parse_iso_dt(task.created_at)

    for alias in sorted(profile.repos):
        repo_cfg = profile.repos[alias]
        repo_root = repo_cfg.path.resolve()
        rev = bases.get(alias) or resolve_base_ref(repo_cfg.base, repo_root)

        # 1. Inspect branches referencing task key (ignore stale historical branches older than task creation by >7d)
        refs = _safe_git_lines(
            repo_root,
            "for-each-ref",
            "--format=%(refname:short)\t%(committerdate:iso-strict)",
            "refs/heads",
            "refs/remotes",
        )
        for line in refs:
            ref, _, ref_date = line.partition("\t")
            if key_lower and key_lower in ref.lower():
                if task_created_dt is not None:
                    ref_dt = _parse_iso_dt(ref_date)
                    if ref_dt is not None and ref_dt < task_created_dt - timedelta(days=7):
                        continue
                qref = f"{alias}:{ref}"
                if "repair/" in ref.lower():
                    autofixer_branches.append(qref)
                else:
                    active_dev_branches.append(qref)

        # 2. Search commits explicitly referencing task key (ignore stale historical commits older than task creation by >7d)
        if key_lower:
            grep_args = [
                "log",
                rev,
                f"--grep={task.key}",
                "--regexp-ignore-case",
                "--max-count=10",
                "--pretty=format:%h%x1f%aI%x1f%s",
            ]
            if task_created_dt is not None:
                grep_args.insert(2, f"--since={(task_created_dt - timedelta(days=7)).isoformat()}")
            grep_lines = _safe_git_lines(repo_root, *grep_args)
            for gl in grep_lines:
                parts = gl.split("\x1f", 2)
                if len(parts) == 3:
                    key_commits.append(
                        {
                            "repo": alias,
                            "sha": parts[0],
                            "date": parts[1],
                            "subject": redact_text(parts[2])[:160],
                        }
                    )

        # 3. Gather commits since task.created_at (or recent tail when created_at unavailable)
        commits, paths = _parse_log_with_files(
            repo_root,
            rev,
            task.created_at.strip(),
            max_recent if task.created_at.strip() else 15,
        )
        for c in commits:
            recent_commits.append(
                {
                    "repo": alias,
                    "sha": c["sha"],
                    "date": c["date"],
                    "subject": c["subject"],
                    "files": [f"{alias}/{f}" for f in c["files"][:20]],
                }
            )
        for p in paths:
            touched_paths.add(f"{alias}/{p}")

    has_post = bool(recent_commits) if task.created_at.strip() else bool(key_commits or active_dev_branches)
    return GitAuditEvidence(
        has_post_creation_commits=has_post,
        active_dev_branches=tuple(sorted(set(active_dev_branches))),
        autofixer_branches=tuple(sorted(set(autofixer_branches))),
        key_commits=tuple(key_commits[:20]),
        recent_commits=tuple(recent_commits[:max_recent]),
        touched_paths=tuple(sorted(touched_paths)[:100]),
    )
