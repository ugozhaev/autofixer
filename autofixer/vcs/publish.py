"""Two-phase multi-repo local branch publication via Git plumbing with crash recovery."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Callable

from ..core.models import PatchSet, ProjectProfile, RepoConfig
from ..core.receipts import ReceiptStore
from .patch import validate_edit_path
from .workspace import check_repo_clean, git_run, resolve_base_ref

logger = logging.getLogger("autofixer.vcs.publish")

SAFE_TASK_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CONFLICT_MARKER_RE = re.compile(r"(?m)^(?:<{7}\s|={7}$|>{7}\s)")


def has_conflict_markers(text: str) -> bool:
    """Return True when text contains unresolved Git merge conflict markers."""
    return bool(_CONFLICT_MARKER_RE.search(text))


@dataclass(frozen=True)
class ConflictResolutionSeed:
    repo: str
    branch: str
    old_branch_sha: str
    target_sha: str
    merged_files: dict[str, str]
    clean_files: tuple[str, ...]
    conflicting_files: tuple[str, ...]
    branch_diff_by_file: dict[str, str]


@dataclass(frozen=True)
class MergeConflictCheck:
    repo: str
    target_ref: str
    target_sha: str
    has_conflicts: bool
    already_merged: bool = False
    conflicting_files: tuple[str, ...] = ()


def _resolve_pr_target_ref(repo: RepoConfig, *, fetch: bool = True, update_remote_tracking: bool = True) -> tuple[str, str]:
    """Resolve (target_ref, target_sha) for PR merge checks, optionally refreshing remote ref without touching working tree."""
    root = repo.path.resolve()
    base_ref = resolve_base_ref(repo.base, root)
    remote = repo.delivery.remote or "origin"
    target_branch = repo.delivery.target_branch.strip()
    if not target_branch and base_ref.startswith("refs/remotes/"):
        remote_spec = base_ref[len("refs/remotes/"):]
        if "/" in remote_spec:
            remote, target_branch = remote_spec.split("/", 1)
    if target_branch:
        remote_ref = f"refs/remotes/{remote}/{target_branch}"
        if fetch:
            try:
                if update_remote_tracking:
                    git_run(root, "fetch", remote, target_branch, timeout=20)
                else:
                    # Fetch into FETCH_HEAD only so refs/remotes/<remote>/<branch> stays pinned to ws.bases during publication.
                    git_run(root, "fetch", "--no-tags", "--refmap=", remote, f"refs/heads/{target_branch}", timeout=20)
                    sha = git_run(root, "rev-parse", "--verify", "FETCH_HEAD").decode().strip()
                    return remote_ref, sha
            except subprocess.SubprocessError:
                pass
        try:
            sha = git_run(root, "rev-parse", "--verify", remote_ref).decode().strip()
            return remote_ref, sha
        except subprocess.SubprocessError:
            pass
    sha = git_run(root, "rev-parse", "--verify", base_ref).decode().strip()
    return base_ref, sha


def _parse_merge_tree_conflicts(stdout: str) -> tuple[str, ...]:
    """Parse conflicting relative file paths from `git merge-tree --write-tree --name-only` output."""
    lines = [line.strip() for line in stdout.splitlines()]
    if not lines:
        return ()
    # Line 0 is the resulting tree OID; subsequent lines up to the first blank line are conflicted paths.
    files: list[str] = []
    for line in lines[1:]:
        if not line:
            break
        if line not in files:
            files.append(line)
    return tuple(files)


def check_merge_conflicts(
    repo: RepoConfig,
    commit_or_ref: str,
    *,
    fetch: bool = True,
    update_remote_tracking: bool = True,
) -> MergeConflictCheck:
    """Non-mutating 3-way merge check against target ref using `git merge-tree --write-tree --name-only`."""
    root = repo.path.resolve()
    target_ref, target_sha = _resolve_pr_target_ref(
        repo,
        fetch=fetch,
        update_remote_tracking=update_remote_tracking,
    )
    commit_sha = git_run(root, "rev-parse", "--verify", commit_or_ref).decode().strip()

    # Check whether commit is already merged into target_ref.
    anc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), "merge-base", "--is-ancestor", commit_sha, target_sha],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if anc.returncode == 0:
        return MergeConflictCheck(
            repo=repo.alias,
            target_ref=target_ref,
            target_sha=target_sha,
            has_conflicts=False,
            already_merged=True,
            conflicting_files=(),
        )

    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(root),
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            target_sha,
            commit_sha,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode == 0:
        return MergeConflictCheck(
            repo=repo.alias,
            target_ref=target_ref,
            target_sha=target_sha,
            has_conflicts=False,
            already_merged=False,
            conflicting_files=(),
        )
    if proc.returncode == 1:
        return MergeConflictCheck(
            repo=repo.alias,
            target_ref=target_ref,
            target_sha=target_sha,
            has_conflicts=True,
            already_merged=False,
            conflicting_files=_parse_merge_tree_conflicts(proc.stdout),
        )
    # Fail open only if host git does not support --write-tree (rc=129) or unexpected non-conflict error.
    logger.warning("git merge-tree returned rc=%s for repo=%s: %s", proc.returncode, repo.alias, (proc.stderr or "").strip()[:200])
    return MergeConflictCheck(
        repo=repo.alias,
        target_ref=target_ref,
        target_sha=target_sha,
        has_conflicts=False,
        already_merged=False,
        conflicting_files=(),
    )


def check_patch_merge_conflicts(
    profile: ProjectProfile,
    bases: dict[str, str],
    patch: PatchSet,
    *,
    fetch: bool = True,
) -> dict[str, tuple[str, ...]]:
    """Simulate merging an unpublished PatchSet against refreshed target refs without mutating any ref or working tree."""
    conflicts: dict[str, tuple[str, ...]] = {}
    for alias in patch.affected_repos:
        repo_cfg = profile.repos[alias]
        is_remote_or_pr = (
            repo_cfg.delivery.mode == "draft_pr"
            or bool(repo_cfg.delivery.target_branch)
            or resolve_base_ref(repo_cfg.base, repo_cfg.path.resolve()).startswith("refs/remotes/")
        )
        if not is_remote_or_pr:
            continue
        commit_sha, _ = _prepare_repo_commit(
            repo_cfg,
            bases[alias],
            patch.files_by_repo[alias],
            "Autofixer: merge-conflict precheck",
            skip_base_check=True,
        )
        res = check_merge_conflicts(
            repo_cfg,
            commit_sha,
            fetch=fetch,
            update_remote_tracking=False,
        )
        if res.has_conflicts:
            conflicts[alias] = res.conflicting_files or ("<conflict>",)
    return conflicts


def build_conflict_resolution_seed(
    repo: RepoConfig,
    branch: str,
    *,
    target_sha: str = "",
) -> ConflictResolutionSeed | None:
    """Build a non-mutating 3-way merge seed against fresh target_sha when `branch` has conflicts.

    Returns None when `branch` already merges cleanly (or is already merged).
    Raises ValueError if the branch ref is missing or any merged path violates edit/security policy.
    """
    root = repo.path.resolve()
    remote = repo.delivery.remote or "origin"
    old_branch_sha = ""
    for candidate_ref in (f"refs/heads/{branch}", f"refs/remotes/{remote}/{branch}"):
        try:
            old_branch_sha = git_run(root, "rev-parse", "--verify", candidate_ref).decode().strip()
            if old_branch_sha:
                break
        except subprocess.SubprocessError:
            continue
    if not old_branch_sha:
        raise ValueError(f"repo {repo.alias}: prior repair branch ref not found: {branch}")

    eff_target_sha = target_sha.strip() or git_run(root, "rev-parse", "--verify", resolve_base_ref(repo.base, root)).decode().strip()
    anc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), "merge-base", "--is-ancestor", old_branch_sha, eff_target_sha],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if anc.returncode == 0:
        return None

    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(root),
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            eff_target_sha,
            old_branch_sha,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode == 0:
        return None
    if proc.returncode != 1:
        raise ValueError(f"repo {repo.alias}: git merge-tree failed (rc={proc.returncode})")

    lines = [line.strip() for line in proc.stdout.splitlines()]
    if not lines or not lines[0]:
        raise ValueError(f"repo {repo.alias}: git merge-tree did not return a tree OID")
    tree_oid = lines[0]
    conflicting = _parse_merge_tree_conflicts(proc.stdout)
    if not conflicting:
        raise ValueError(f"repo {repo.alias}: git merge-tree reported conflict without file list")

    diff_raw = git_run(root, "diff", "--no-renames", "--name-only", "-z", eff_target_sha, tree_oid)
    changed_paths = sorted({p for p in diff_raw.decode("utf-8").split("\0") if p} | set(conflicting))
    if not changed_paths:
        raise ValueError(f"repo {repo.alias}: empty merged change set")

    merged_files: dict[str, str] = {}
    for rel in changed_paths:
        validate_edit_path(repo, rel)
        raw_blob = git_run(root, "show", f"{tree_oid}:{rel}")
        try:
            text = raw_blob.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"non-UTF-8 merged file: {repo.alias}/{rel}") from exc
        merged_files[rel] = text

    merge_base = ""
    try:
        merge_base = git_run(root, "merge-base", eff_target_sha, old_branch_sha).decode().strip()
    except subprocess.SubprocessError:
        merge_base = ""

    branch_diff_by_file: dict[str, str] = {}
    for rel in conflicting:
        if merge_base:
            try:
                raw_diff = git_run(root, "diff", "--no-renames", merge_base, old_branch_sha, "--", rel)
                branch_diff_by_file[rel] = raw_diff.decode("utf-8", errors="replace")
            except subprocess.SubprocessError:
                branch_diff_by_file[rel] = ""

    conflict_set = set(conflicting)
    clean_files = tuple(p for p in changed_paths if p not in conflict_set)
    return ConflictResolutionSeed(
        repo=repo.alias,
        branch=branch,
        old_branch_sha=old_branch_sha,
        target_sha=eff_target_sha,
        merged_files=merged_files,
        clean_files=clean_files,
        conflicting_files=conflicting,
        branch_diff_by_file=branch_diff_by_file,
    )


def publish_merge_resolution(
    profile: ProjectProfile,
    branch: str,
    old_commits: dict[str, str],
    target_bases: dict[str, str],
    patch: PatchSet,
    *,
    can_publish: Callable[[], bool] | None = None,
    commit_summary: str = "",
) -> PublishResult:
    """Publish a 2-parent fast-forward merge commit onto an existing repair branch without force-push."""
    affected = patch.affected_repos
    if not affected:
        raise ValueError("no modified repositories to publish")

    prepared_commits: dict[str, str] = {}
    file_hashes: dict[str, dict[str, str]] = {}
    affected_bases: dict[str, str] = {}
    msg = commit_summary or f"Autofixer: resolve merge conflict on {branch}"

    for alias in affected:
        repo_cfg = profile.repos[alias]
        root = repo_cfg.path.resolve()
        target_sha = target_bases[alias]
        old_sha = old_commits.get(alias, "").strip()
        if not old_sha:
            raise ValueError(f"repo {alias}: missing prior branch commit for merge resolution")
        check_repo_clean(repo_cfg, expected_base=target_sha)
        files = patch.files_by_repo[alias]
        if not files:
            raise ValueError(f"empty change set for repo {alias}")

        hashes: dict[str, str] = {}
        encoded_files: dict[str, bytes] = {}
        for rel, text in files.items():
            validate_edit_path(repo_cfg, rel)
            if has_conflict_markers(text):
                raise ValueError(f"unresolved conflict markers remain in {alias}/{rel}")
            body = text.encode("utf-8")
            dest = root / rel
            if dest.exists() and dest.is_symlink():
                raise ValueError(f"symlink destination rejected: {alias}/{rel}")
            encoded_files[rel] = body
            hashes[rel] = hashlib.sha256(body).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            index = str(Path(tmp) / "index")
            git_run(root, "read-tree", target_sha, index=index)
            for rel, body in encoded_files.items():
                blob = git_run(root, "hash-object", "-w", "--stdin", data=body).decode().strip()
                git_run(root, "update-index", "--add", "--cacheinfo", "100644", blob, rel, index=index)
            tree = git_run(root, "write-tree", index=index).decode().strip()

        diff_raw = git_run(root, "diff", "--no-renames", "--name-only", "-z", target_sha, tree)
        changed = {p for p in diff_raw.decode("utf-8").split("\0") if p}
        if not changed.issubset(set(encoded_files)):
            raise ValueError(f"unexpected paths in resolved tree for {alias}")

        # 2-parent merge commit: parent 1 = existing PR branch tip (enables fast-forward push), parent 2 = fresh target tip.
        commit = git_run(root, "commit-tree", tree, "-p", old_sha, "-p", target_sha, "-m", msg).decode().strip()
        prepared_commits[alias] = commit
        file_hashes[alias] = hashes
        affected_bases[alias] = target_sha

    if can_publish is not None and not can_publish():
        raise RuntimeError("ownership or workspace verification failed before ref update")
    for alias in affected:
        check_repo_clean(profile.repos[alias], expected_base=affected_bases[alias])

    ref = "refs/heads/" + branch
    for alias in affected:
        repo_cfg = profile.repos[alias]
        root = repo_cfg.path.resolve()
        commit_sha = prepared_commits[alias]
        existing_local = git_run(root, "for-each-ref", "--format=%(objectname)", ref).decode().strip()
        if existing_local:
            if existing_local != old_commits[alias]:
                raise ValueError(f"repo {alias}: local branch {branch} moved from {old_commits[alias][:8]} to {existing_local[:8]}")
            git_run(root, "update-ref", ref, commit_sha, existing_local)
        else:
            git_run(root, "update-ref", ref, commit_sha, "0" * len(commit_sha))

    return PublishResult(
        branch=branch,
        commits=prepared_commits,
        bases=affected_bases,
        file_hashes=file_hashes,
    )


def repair_branch_name(task_key: str, task_version: int) -> str:
    if not isinstance(task_key, str) or not SAFE_TASK_RE.fullmatch(task_key) or ".." in task_key:
        raise ValueError(f"invalid task key for branch: {task_key!r}")
    if type(task_version) is not int or task_version < 1:
        raise ValueError("task_version must be positive int")
    return f"repair/{task_key.lower()}-v{task_version}"


@dataclass(frozen=True)
class PublishResult:
    branch: str
    commits: dict[str, str]
    bases: dict[str, str]
    file_hashes: dict[str, dict[str, str]]


def _is_ref_published(repo: RepoConfig, branch: str, base_sha: str, commit_sha: str) -> bool:
    root = repo.path.resolve()
    ref = "refs/heads/" + branch
    current = git_run(root, "for-each-ref", "--format=%(objectname)", ref).decode().strip()
    if current != commit_sha:
        return False
    accepted = git_run(root, "rev-parse", "--verify", resolve_base_ref(repo.base, root)).decode().strip()
    if accepted != base_sha:
        return False
    parent = git_run(root, "show", "-s", "--format=%P", commit_sha).decode().strip()
    return parent == base_sha


def _prepare_repo_commit(
    repo: RepoConfig,
    base_sha: str,
    files: dict[str, str],
    commit_message: str,
    *,
    skip_base_check: bool = False,
) -> tuple[str, dict[str, str]]:
    root = repo.path.resolve()
    if not skip_base_check:
        check_repo_clean(repo, expected_base=base_sha)
    if not files:
        raise ValueError(f"empty change set for repo {repo.alias}")

    hashes: dict[str, str] = {}
    encoded_files: dict[str, bytes] = {}
    for rel, text in files.items():
        validate_edit_path(repo, rel)
        body = text.encode("utf-8")
        dest = root / rel
        if dest.exists() and dest.is_symlink():
            raise ValueError(f"symlink destination rejected: {repo.alias}/{rel}")
        encoded_files[rel] = body
        hashes[rel] = hashlib.sha256(body).hexdigest()

    with tempfile.TemporaryDirectory() as tmp:
        index = str(Path(tmp) / "index")
        git_run(root, "read-tree", base_sha, index=index)
        for rel, body in encoded_files.items():
            blob = git_run(root, "hash-object", "-w", "--stdin", data=body).decode().strip()
            git_run(root, "update-index", "--add", "--cacheinfo", "100644", blob, rel, index=index)
        tree = git_run(root, "write-tree", index=index).decode().strip()

    diff_raw = git_run(root, "diff", "--no-renames", "--name-only", "-z", base_sha, tree)
    changed = {p for p in diff_raw.decode("utf-8").split("\0") if p}
    if not changed.issubset(set(encoded_files)):
        raise ValueError(f"unexpected paths in prepared tree for {repo.alias}")
    commit = git_run(root, "commit-tree", tree, "-p", base_sha, "-m", commit_message).decode().strip()
    return commit, hashes


def _verify_prepared_commit(
    repo: RepoConfig,
    base_sha: str,
    commit_sha: str,
    expected_hashes: dict[str, str],
) -> bool:
    root = repo.path.resolve()
    if git_run(root, "show", "-s", "--format=%P", commit_sha).decode().strip() != base_sha:
        return False
    for rel, expected_sha in expected_hashes.items():
        validate_edit_path(repo, rel)
        if not git_run(root, "ls-tree", commit_sha, "--", rel).startswith(b"100644 blob "):
            return False
        blob = git_run(root, "show", f"{commit_sha}:{rel}")
        if hashlib.sha256(blob).hexdigest() != expected_sha:
            return False
    diff_raw = git_run(root, "diff", "--no-renames", "--name-only", "-z", base_sha, commit_sha)
    changed = {p for p in diff_raw.decode("utf-8").split("\0") if p}
    return changed.issubset(set(expected_hashes))


def _branch_ref_exists_in_repo(repo: RepoConfig, branch: str) -> bool:
    """Return True if `branch` already exists locally or as a remote-tracking ref in `repo`."""
    root = repo.path.resolve()
    remote = repo.delivery.remote or "origin"
    refs = (f"refs/heads/{branch}", f"refs/remotes/{remote}/{branch}")
    out = git_run(root, "for-each-ref", "--format=%(refname)", *refs).decode().strip()
    return bool(out)


def _choose_unused_repair_branch(
    profile: ProjectProfile,
    affected: tuple[str, ...],
    task_key: str,
    task_version: int,
) -> str:
    """Pick `repair/<key>-v<version>` if unused across all affected repos, else `-r2`, `-r3`, ..."""
    base_branch = repair_branch_name(task_key, task_version)
    candidate = base_branch
    for rev in range(2, 1000):
        if not any(_branch_ref_exists_in_repo(profile.repos[alias], candidate) for alias in affected):
            return candidate
        candidate = f"{base_branch}-r{rev}"
    raise RuntimeError(f"could not allocate unused repair branch for {task_key} v{task_version}")


def publish_multi_repo(
    profile: ProjectProfile,
    bases: dict[str, str],
    patch: PatchSet,
    task_key: str,
    task_version: int,
    *,
    receipt_store: ReceiptStore | None = None,
    receipt_context: dict[str, Any] | None = None,
    can_publish: Callable[[], bool] | None = None,
    commit_summary: str = "",
    fail_after_repo: str | None = None,
) -> PublishResult:
    """Two-phase publish across all modified repos with durable recovery receipt."""
    affected = patch.affected_repos
    if not affected:
        raise ValueError("no modified repositories to publish")
    branch = _choose_unused_repair_branch(profile, affected, task_key, task_version)

    # Phase 1: create commit objects in every affected repository (no ref mutations yet).
    prepared_commits: dict[str, str] = {}
    file_hashes: dict[str, dict[str, str]] = {}
    affected_bases: dict[str, str] = {}
    msg = commit_summary or f"Autofixer: repair {task_key} (v{task_version})"
    for alias in affected:
        repo_cfg = profile.repos[alias]
        base_sha = bases[alias]
        affected_bases[alias] = base_sha
        commit_sha, hashes = _prepare_repo_commit(repo_cfg, base_sha, patch.files_by_repo[alias], msg)
        prepared_commits[alias] = commit_sha
        file_hashes[alias] = hashes

    # Persist durable publishing intent before touching any branch ref.
    published_refs = {alias: False for alias in affected}
    base_receipt = dict(receipt_context or {})
    base_receipt.update(
        {
            "status": "publishing",
            "key": task_key,
            "version": task_version,
            "branch": branch,
            "bases": affected_bases,
            "prepared_commits": prepared_commits,
            "file_hashes": file_hashes,
            "published_refs": published_refs,
        }
    )
    if receipt_store is not None:
        receipt_store.write(base_receipt)

    # Re-verify ownership, lease, and clean base revisions before ref updates.
    if can_publish is not None and not can_publish():
        raise RuntimeError("ownership or workspace verification failed before ref update")
    for alias in affected:
        check_repo_clean(profile.repos[alias], expected_base=affected_bases[alias])

    # Phase 2: atomically create identical branch ref in each affected repo.
    ref = "refs/heads/" + branch
    for alias in affected:
        repo_cfg = profile.repos[alias]
        commit_sha = prepared_commits[alias]
        git_run(repo_cfg.path.resolve(), "update-ref", ref, commit_sha, "0" * len(commit_sha))
        published_refs[alias] = True
        if receipt_store is not None:
            receipt_store.write(dict(base_receipt, published_refs=dict(published_refs)))
        if fail_after_repo == alias:
            raise RuntimeError(f"simulated crash after publishing {alias}")

    if receipt_store is not None:
        receipt_store.write(dict(base_receipt, status="published", published_refs=dict(published_refs)))

    return PublishResult(
        branch=branch,
        commits=prepared_commits,
        bases=affected_bases,
        file_hashes=file_hashes,
    )


def resume_publication(
    profile: ProjectProfile,
    receipt_store: ReceiptStore,
    *,
    can_publish: Callable[[], bool],
) -> PublishResult | None:
    """Recover an interrupted two-phase multi-repo publication from durable receipt."""
    data = receipt_store.read()
    if not data or data.get("status") != "publishing":
        return None
    branch = data["branch"]
    bases: dict[str, str] = data["bases"]
    prepared_commits: dict[str, str] = data["prepared_commits"]
    file_hashes: dict[str, dict[str, str]] = data["file_hashes"]
    published_refs: dict[str, bool] = dict(data.get("published_refs") or {})
    ref = "refs/heads/" + branch

    try:
        for alias, base_sha in bases.items():
            repo_cfg = profile.repos[alias]
            check_repo_clean(repo_cfg, expected_base=base_sha)
            commit_sha = prepared_commits[alias]
            if not _verify_prepared_commit(repo_cfg, base_sha, commit_sha, file_hashes[alias]):
                raise ValueError(f"prepared commit integrity failed for {alias}")
            existing = git_run(repo_cfg.path.resolve(), "for-each-ref", "--format=%(objectname)", ref).decode().strip()
            if existing and existing != commit_sha:
                raise ValueError(f"branch ref diverged for {alias}")
        if not can_publish():
            raise RuntimeError("ownership lost before completing publication")
        for alias, commit_sha in prepared_commits.items():
            repo_cfg = profile.repos[alias]
            if not _is_ref_published(repo_cfg, branch, bases[alias], commit_sha):
                git_run(repo_cfg.path.resolve(), "update-ref", ref, commit_sha, "0" * len(commit_sha))
            published_refs[alias] = True
            receipt_store.write(dict(data, published_refs=dict(published_refs)))
    except (ValueError, RuntimeError, OSError) as exc:
        receipt_store.quarantine(
            data["key"],
            dict(data, published_refs=published_refs, recovery_error=str(exc)),
            reason="partial_publish_recovery_failed",
        )
        return None

    receipt_store.write(dict(data, status="published", published_refs=dict(published_refs)))
    return PublishResult(branch=branch, commits=prepared_commits, bases=bases, file_hashes=file_hashes)


def recover_interrupted_publications(
    profiles: list[ProjectProfile],
    state_dir: Path,
    *,
    lease_factory: Callable[[], Any] | None = None,
    journal: Any | None = None,
) -> list[dict[str, Any]]:
    """Scan project receipts for interrupted two-phase publications and finish or quarantine them."""
    from uuid import uuid4

    from ..core.lease import LeaseError

    results: list[dict[str, Any]] = []
    receipts_dir = Path(state_dir) / "receipts"
    for profile in profiles:
        rs = ReceiptStore(receipts_dir / f"{profile.id}.json")
        try:
            data = rs.read()
        except (OSError, ValueError) as exc:
            logger.warning("Failed reading receipt for %s: %s", profile.id, exc)
            continue
        if not data or data.get("status") != "publishing":
            continue
        task_key = str(data.get("key") or "").strip()
        if not task_key:
            continue
        lease_key = f"{profile.tracker.board_id}:{task_key}"
        lease = lease_factory() if lease_factory is not None else None
        token = str(uuid4())
        try:
            if lease is not None:
                try:
                    lease.acquire(lease_key, token)
                except LeaseError:
                    continue

            def _still_owned(_lease: Any = lease, _key: str = lease_key) -> bool:
                return _lease.owned(_key) if _lease is not None else True

            resumed = resume_publication(profile, rs, can_publish=_still_owned)
            entry = {
                "project_id": profile.id,
                "task_key": task_key,
                "branch": str(data.get("branch") or ""),
                "status": "recovered" if resumed is not None else "quarantined",
            }
            results.append(entry)
            if journal is not None:
                journal.emit(
                    str(uuid4()),
                    "publish_recovery",
                    "confirmed" if resumed is not None else "failed",
                    entry,
                    project_id=profile.id,
                    run_id=str(data.get("run_id") or ""),
                    task_key=task_key,
                    task_version=int(data.get("version") or 0),
                )
        finally:
            if lease is not None:
                lease.close()
    return results
