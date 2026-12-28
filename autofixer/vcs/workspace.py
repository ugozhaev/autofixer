"""Coordinated read-only multi-repo workspace snapshots via detached --no-checkout worktrees."""
from contextlib import contextmanager
from dataclasses import dataclass
from fnmatch import fnmatch
import hashlib
import logging
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
from tempfile import TemporaryDirectory
from typing import Iterator

from ..core.models import ProjectProfile, RepoConfig
from ..core.security import is_forbidden_path, is_safe_relative_path, validate_source_text

logger = logging.getLogger("autofixer.vcs.workspace")


def git_run(
    repo_root: Path,
    *args: str,
    data: bytes | None = None,
    index: str | None = None,
    timeout: int = 20,
) -> bytes:
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HUSKY": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -o BatchMode=yes"),
    }
    if os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    if index:
        env["GIT_INDEX_FILE"] = index
    return subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "user.name=Autofixer",
            "-c",
            "user.email=autofixer@localhost",
            "-C",
            str(repo_root),
            *args,
        ],
        env=env,
        input=data,
        capture_output=True,
        check=True,
        timeout=timeout,
    ).stdout


def match_glob(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob pattern supporting **."""
    norm_path = path.strip("/")
    norm_pat = pattern.strip("/")
    if norm_pat in ("**", "*"):
        return True
    if fnmatch(norm_path, norm_pat):
        return True
    # Handle patterns like src/**/*.py matching src/app.py as well as src/a/b.py
    if "/**/" in norm_pat:
        collapsed = norm_pat.replace("/**/", "/")
        if fnmatch(norm_path, collapsed):
            return True
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3]
        if norm_path == prefix or norm_path.startswith(prefix + "/"):
            return True
    return PurePosixPath(norm_path).match(norm_pat)


def path_matches_any(path: str, patterns: tuple[str, ...]) -> bool:
    return any(match_glob(path, pat) for pat in patterns)


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    try:
        git_run(repo_root, "show-ref", "--verify", "--quiet", ref)
        return True
    except subprocess.SubprocessError:
        return False


def _git_remotes(repo_root: Path) -> set[str]:
    try:
        out = git_run(repo_root, "remote").decode("utf-8", errors="replace")
        return {line.strip() for line in out.splitlines() if line.strip()}
    except subprocess.SubprocessError:
        return set()


def resolve_base_ref(base: str, repo_root: Path | None = None) -> str:
    """Resolve `base` into a full Git ref, supporting slashed local branches like `hackathon/answer-checker`.

    When `repo_root` is provided, distinguishes `<remote>/<branch>` from a local branch containing `/`
    by checking existing `refs/remotes/<base>`, `refs/heads/<base>`, and configured Git remotes.
    """
    if base.startswith("refs/"):
        return base
    if "/" not in base:
        return "refs/heads/" + base
    if repo_root is None:
        return "refs/remotes/" + base
    root = repo_root.resolve()
    local_ref = "refs/heads/" + base
    if not root.is_dir():
        return local_ref
    remote_ref = "refs/remotes/" + base
    if _git_ref_exists(root, remote_ref):
        return remote_ref
    if _git_ref_exists(root, local_ref):
        return local_ref
    first_seg = base.split("/", 1)[0]
    if first_seg in _git_remotes(root):
        return remote_ref
    return local_ref


def resolve_target_branch_name(repo: RepoConfig) -> str:
    """Resolve the bare target branch name for PR hosting APIs (preserving slashes in branch names)."""
    explicit = repo.delivery.target_branch.strip()
    if explicit:
        return explicit
    root = repo.path.resolve() if repo.path.is_dir() else None
    base_ref = resolve_base_ref(repo.base, root)
    if base_ref.startswith("refs/heads/"):
        return base_ref[len("refs/heads/"):]
    if base_ref.startswith("refs/remotes/"):
        rest = base_ref[len("refs/remotes/"):]
        return rest.split("/", 1)[1] if "/" in rest else rest
    return repo.base.rsplit("/", 1)[-1]


def check_repo_clean(repo: RepoConfig, expected_base: str | None = None) -> str:
    root = repo.path.resolve()
    if root != repo.path.resolve() or not root.is_dir():
        raise ValueError(f"repository path does not exist: {repo.path}")
    base_ref = resolve_base_ref(repo.base, root)
    try:
        accepted = git_run(root, "rev-parse", "--verify", base_ref).decode().strip()
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"repo {repo.alias}: base ref {base_ref!r} (from base={repo.base!r}) not found") from exc
    if base_ref.startswith("refs/heads/"):
        head = git_run(root, "rev-parse", "--verify", "HEAD").decode().strip()
        if head != accepted:
            raise ValueError(f"repo {repo.alias}: HEAD ({head[:8]}) != accepted base {repo.base} ({accepted[:8]})")
        dirty = git_run(root, "status", "--porcelain", "--untracked-files=all")
        if dirty:
            raise ValueError(f"repo {repo.alias}: working tree has uncommitted or untracked files")
    if expected_base is not None and accepted != expected_base:
        raise ValueError(f"repo {repo.alias}: base branch drifted from {expected_base[:8]} to {accepted[:8]}")
    return accepted


def list_tree_blobs(repo_root: Path, revision: str) -> dict[str, tuple[str, str]]:
    """Return {relative_path: (mode, blob_sha)} for all regular blobs in revision."""
    raw = git_run(repo_root, "ls-tree", "-rz", revision)
    entries: dict[str, tuple[str, str]] = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, name_bytes = entry.split(b"\t", 1)
        parts = meta.decode().split()
        mode, obj_type, blob_sha = parts[0], parts[1], parts[2]
        if obj_type != "blob":
            continue
        rel = name_bytes.decode("utf-8")
        entries[rel] = (mode, blob_sha)
    return entries


def _batch_read_blobs(repo_root: Path, items: list[tuple[str, str]]) -> dict[str, bytes]:
    """Read multiple Git blobs in one `git cat-file --batch` call via communicate() (no pipe deadlock)."""
    if not items:
        return {}
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HUSKY": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    payload = "".join(f"{sha}\n" for _, sha in items).encode("ascii")
    raw = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo_root),
            "cat-file",
            "--batch",
        ],
        env=env,
        input=payload,
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout

    out: dict[str, bytes] = {}
    pos = 0
    total = len(raw)
    for rel, _ in items:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            break
        header = raw[pos:nl].decode("utf-8", errors="replace").strip().split()
        pos = nl + 1
        if len(header) < 3 or header[1] == "missing":
            continue
        size = int(header[2])
        end = pos + size
        if end > total:
            break
        out[rel] = raw[pos:end]
        pos = end + 1  # skip trailing LF
    return out


def read_approved_repo_snapshot(repo: RepoConfig, base_sha: str, *, include_tests: bool = False) -> dict[str, bytes]:
    """Export only profile-approved, non-forbidden, credential-free regular blobs from base_sha."""
    root = repo.path.resolve()
    blobs = list_tree_blobs(root, base_sha)
    candidates: list[tuple[str, str]] = []
    for rel, (mode, blob_sha) in sorted(blobs.items()):
        if not is_safe_relative_path(rel):
            continue
        if is_forbidden_path(rel):
            continue
        if not include_tests and path_matches_any(rel, repo.forbidden_paths):
            continue
        if not path_matches_any(rel, repo.read_paths) and not path_matches_any(rel, repo.edit_paths):
            continue
        if mode not in ("100644", "100755"):
            continue
        candidates.append((rel, blob_sha))

    raw_blobs = _batch_read_blobs(root, candidates)
    result: dict[str, bytes] = {}
    excluded_sensitive = 0
    for rel, _ in candidates:
        data = raw_blobs.get(rel)
        if data is None or len(data) > repo.max_file_bytes:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        try:
            validate_source_text(text)
        except ValueError:
            excluded_sensitive += 1
            continue
        result[rel] = data
    if excluded_sensitive:
        logger.warning(
            "Excluded %d file(s) from repo=%s snapshot due to detected credentials or binary content",
            excluded_sensitive,
            repo.alias,
        )
    return result


@dataclass
class MultiRepoWorkspace:
    profile: ProjectProfile
    root: Path
    bases: dict[str, str]
    expected_blobs: dict[str, dict[str, bytes]]

    def read_text(self, repo_alias: str, rel_path: str) -> str:
        if repo_alias not in self.expected_blobs or rel_path not in self.expected_blobs[repo_alias]:
            raise KeyError(f"file not in approved snapshot: {repo_alias}/{rel_path}")
        return (self.root / repo_alias / rel_path).read_text(encoding="utf-8")

    def files_by_repo(self) -> dict[str, dict[str, str]]:
        return {
            alias: {rel: data.decode("utf-8") for rel, data in blobs.items()}
            for alias, blobs in self.expected_blobs.items()
        }

    def export_sanitized_dir(
        self,
        dest: Path,
        *,
        overlay: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, dict[str, str]]:
        """Export the already-sanitized multi-repo snapshot (plus optional overlay) into a clean directory."""
        dest.mkdir(parents=True, exist_ok=True)
        os.chmod(dest, 0o755)
        baseline = self.files_by_repo()
        for alias, files in baseline.items():
            repo_dir = dest / alias
            repo_dir.mkdir(parents=True, exist_ok=True)
            merged = dict(files)
            if overlay and alias in overlay:
                merged.update(overlay[alias])
            for rel, content in merged.items():
                target = repo_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        return baseline

    def tree_paths(self) -> list[str]:
        paths: list[str] = []
        for alias in sorted(self.bases):
            blobs = list_tree_blobs(self.profile.repos[alias].path.resolve(), self.bases[alias])
            repo_cfg = self.profile.repos[alias]
            for rel in sorted(blobs):
                if is_forbidden_path(rel) or path_matches_any(rel, repo_cfg.forbidden_paths):
                    continue
                paths.append(f"{alias}/{rel}")
        return paths

    def verify(self, *, check_bases: bool = True) -> None:
        """Re-check exported workspace bytes and (when check_bases=True) every repo base commit."""
        if check_bases:
            for alias, repo_cfg in self.profile.repos.items():
                check_repo_clean(repo_cfg, expected_base=self.bases[alias])
        if self.root.resolve() != self.root or not self.root.is_dir():
            raise ValueError("workspace root compromised")
        expected_flat: dict[Path, bytes] = {}
        dirs: set[Path] = {Path(".")}
        for alias, blobs in self.expected_blobs.items():
            dirs.add(Path(alias))
            for rel, data in blobs.items():
                p = Path(alias) / rel
                expected_flat[p] = data
                for parent in p.parents:
                    dirs.add(parent)
        pending = [self.root]
        while pending:
            current = pending.pop()
            for entry in current.iterdir():
                rel_path = entry.relative_to(self.root)
                info = entry.lstat()
                if rel_path in dirs and stat.S_ISDIR(info.st_mode):
                    pending.append(entry)
                elif (
                    rel_path not in expected_flat
                    or not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or entry.read_bytes() != expected_flat.pop(rel_path)
                ):
                    raise ValueError(f"workspace tampered: {rel_path}")
        if expected_flat:
            raise ValueError("workspace missing expected files")

    def snapshot_digest(self) -> str:
        hasher = hashlib.sha256()
        for alias in sorted(self.bases):
            hasher.update(f"{alias}:{self.bases[alias]}\n".encode())
        return hasher.hexdigest()


@contextmanager
def open_multi_repo_workspace(profile: ProjectProfile, task_key: str, task_version: int) -> Iterator[MultiRepoWorkspace]:
    bases: dict[str, str] = {}
    for alias, repo_cfg in profile.repos.items():
        if profile.mode == "self_repair":
            # Best-effort fast-forward of an isolated self-repair clone when clean so it always sees latest commits.
            try:
                repo_root = repo_cfg.path.resolve()
                if not git_run(repo_root, "status", "--porcelain").strip():
                    git_run(repo_root, "fetch", "origin", repo_cfg.base, timeout=30)
                    git_run(repo_root, "merge", "--ff-only", f"origin/{repo_cfg.base}")
            except subprocess.SubprocessError:
                pass
        else:
            repo_root = repo_cfg.path.resolve()
            base_ref = resolve_base_ref(repo_cfg.base, repo_root)
            if base_ref.startswith("refs/remotes/"):
                remote_spec = base_ref[len("refs/remotes/"):]
                if "/" in remote_spec:
                    # Best-effort refresh of remote tracking ref (e.g. origin/master) without touching working tree.
                    try:
                        remote_name, remote_branch = remote_spec.split("/", 1)
                        git_run(repo_root, "fetch", remote_name, remote_branch, timeout=30)
                    except subprocess.SubprocessError:
                        pass
        bases[alias] = check_repo_clean(repo_cfg)

    with TemporaryDirectory(prefix=f"autofixer-{profile.id}-v{task_version}-") as tmp:
        tmp_path = Path(tmp).resolve()
        view_root = tmp_path / "sources"
        view_root.mkdir(mode=0o700)
        worktrees: list[tuple[Path, Path]] = []
        expected_blobs: dict[str, dict[str, bytes]] = {}
        try:
            for alias, repo_cfg in profile.repos.items():
                wt = tmp_path / f"wt-{alias}"
                repo_root = repo_cfg.path.resolve()
                git_run(repo_root, "worktree", "add", "--detach", "--no-checkout", str(wt), bases[alias])
                worktrees.append((repo_root, wt))
                wt_head = git_run(wt, "rev-parse", "HEAD").decode().strip()
                if wt_head != bases[alias]:
                    raise ValueError(f"worktree revision mismatch for {alias}")
                blobs = read_approved_repo_snapshot(repo_cfg, bases[alias])
                expected_blobs[alias] = blobs
                (view_root / alias).mkdir(parents=True, exist_ok=True)
                for rel, data in blobs.items():
                    dest = view_root / alias / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
            ws = MultiRepoWorkspace(
                profile=profile,
                root=view_root,
                bases=bases,
                expected_blobs=expected_blobs,
            )
            try:
                yield ws
            finally:
                # Only verify exported snapshot integrity on context exit; base-branch drift is enforced
                # explicitly via ws.verify(check_bases=True) before publication so non-publishing exits
                # (failed/paused/budget_exhausted) never crash the worker when a repo advances mid-run.
                ws.verify(check_bases=False)
        finally:
            for repo_root, wt in worktrees:
                try:
                    git_run(repo_root, "worktree", "remove", "--force", str(wt))
                except subprocess.SubprocessError:
                    pass
