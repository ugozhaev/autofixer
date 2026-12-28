"""Safe opt-in runtime checkout updater with offline smoke-check, detached restart, and rollback."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from uuid import uuid4

from ..observability.journal import EventJournal
from ..observability.store import StateStore
from .security import redact_text

_SERVICE_RE = re.compile(r"^[a-zA-Z0-9_.@-]+\.service$")
_GIT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_./-]{0,127}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")

_SMOKE_IMPORT_CODE = (
    "import autofixer.cli, autofixer.control.service, "
    "autofixer.workflows.engine, autofixer.workflows.supervisor"
)


@dataclass(frozen=True)
class SyncFileSpec:
    src: str
    dst: Path


@dataclass(frozen=True)
class RuntimeDeployConfig:
    enabled: bool = False
    runtime_dir: Path | None = None
    remote: str = "origin"
    branch: str = "main"
    services: tuple[str, ...] = ()
    self_service: str = "autofixer-control.service"
    health_url: str = ""
    health_timeout_s: int = 25
    restart_delay_s: float = 1.0
    rollback_on_failure: bool = True
    auto_sync_branch: bool = False
    sync_files: tuple[SyncFileSpec, ...] = ()


@dataclass(frozen=True)
class DeployResult:
    ok: bool
    status: str
    previous_sha: str = ""
    target_sha: str = ""
    update_available: bool = False
    clean: bool = True
    rolled_back: bool = False
    restarted_services: tuple[str, ...] = ()
    deferred_services: tuple[str, ...] = ()
    synced_files: tuple[str, ...] = ()
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "deployed": self.ok and self.status in ("up_to_date", "deployed", "scheduled_restart"),
            "status": self.status,
            "previous_sha": self.previous_sha,
            "target_sha": self.target_sha,
            "update_available": self.update_available,
            "clean": self.clean,
            "rolled_back": self.rolled_back,
            "restarted_services": list(self.restarted_services),
            "deferred_services": list(self.deferred_services),
            "synced_files": list(self.synced_files),
            "error": self.error,
        }


RunCmdFn = Callable[..., subprocess.CompletedProcess[str]]
HealthProbeFn = Callable[[str], bool]
SpawnDetachedFn = Callable[[list[str]], None]


def load_runtime_deploy_config(exec_cfg: dict[str, Any] | None) -> RuntimeDeployConfig:
    raw = ((exec_cfg or {}).get("runtime") or {}).get("deploy")
    if not isinstance(raw, dict):
        return RuntimeDeployConfig()
    enabled = bool(raw.get("enabled", False))
    raw_dir = str(raw.get("runtime_dir", "") or "").strip()
    runtime_dir = Path(raw_dir).expanduser() if raw_dir else None

    remote = str(raw.get("remote", "origin") or "origin").strip()
    branch = str(raw.get("branch", "main") or "main").strip()
    if not _GIT_NAME_RE.fullmatch(remote) or ".." in remote:
        raise ValueError(f"invalid runtime.deploy.remote: {remote!r}")
    if not _GIT_NAME_RE.fullmatch(branch) or ".." in branch:
        raise ValueError(f"invalid runtime.deploy.branch: {branch!r}")

    raw_services = raw.get("services", [])
    if not isinstance(raw_services, list):
        raise ValueError("runtime.deploy.services must be a list of systemd unit names")
    services: list[str] = []
    for item in raw_services:
        unit = str(item or "").strip()
        if not unit or not _SERVICE_RE.fullmatch(unit):
            raise ValueError(f"invalid systemd service name in runtime.deploy.services: {item!r}")
        if unit not in services:
            services.append(unit)

    self_service = str(raw.get("self_service", "autofixer-control.service") or "autofixer-control.service").strip()
    if self_service and not _SERVICE_RE.fullmatch(self_service):
        raise ValueError(f"invalid runtime.deploy.self_service: {self_service!r}")

    health_url = str(raw.get("health_url", "") or "").strip()
    if health_url and not (health_url.startswith("http://") or health_url.startswith("https://")):
        raise ValueError(f"invalid runtime.deploy.health_url: {health_url!r}")

    health_timeout_s = int(raw.get("health_timeout_s", 25))
    if health_timeout_s < 1 or health_timeout_s > 300:
        raise ValueError("runtime.deploy.health_timeout_s must be in 1..300")

    restart_delay_s = float(raw.get("restart_delay_s", 1.0))
    if restart_delay_s < 0 or restart_delay_s > 30:
        raise ValueError("runtime.deploy.restart_delay_s must be in 0..30")

    rollback_on_failure = bool(raw.get("rollback_on_failure", True))
    auto_sync_branch = bool(raw.get("auto_sync_branch", False))

    raw_sync = raw.get("sync_files", [])
    if not isinstance(raw_sync, list):
        raise ValueError("runtime.deploy.sync_files must be a list of {src, dst} tables")
    sync_files: list[SyncFileSpec] = []
    for item in raw_sync:
        if not isinstance(item, dict):
            raise ValueError("each runtime.deploy.sync_files entry must be a {src, dst} mapping")
        src = str(item.get("src", "") or "").strip()
        dst_raw = str(item.get("dst", "") or "").strip()
        if not src or "\x00" in src or src.startswith("~"):
            raise ValueError(f"invalid runtime.deploy.sync_files src: {src!r}")
        src_p = Path(src)
        if src_p.is_absolute() or ".." in src_p.parts:
            raise ValueError(f"runtime.deploy.sync_files src must be a safe relative path: {src!r}")
        if not dst_raw or "\x00" in dst_raw or dst_raw.endswith(("/", "\\")):
            raise ValueError(f"invalid runtime.deploy.sync_files dst: {dst_raw!r}")
        sync_files.append(SyncFileSpec(src=src_p.as_posix(), dst=Path(dst_raw).expanduser()))

    return RuntimeDeployConfig(
        enabled=enabled,
        runtime_dir=runtime_dir,
        remote=remote,
        branch=branch,
        services=tuple(services),
        self_service=self_service,
        health_url=health_url,
        health_timeout_s=health_timeout_s,
        restart_delay_s=restart_delay_s,
        rollback_on_failure=rollback_on_failure,
        auto_sync_branch=auto_sync_branch,
        sync_files=tuple(sync_files),
    )


def _default_run_cmd(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _default_health_probe(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _default_spawn_detached(argv: list[str]) -> None:
    systemd_run = shutil.which("systemd-run")
    if systemd_run:
        unit_name = f"autofixer-runtime-deploy-{uuid4().hex[:8]}"
        env_args: list[str] = ["--setenv=PYTHONDONTWRITEBYTECODE=1"]
        py_path = os.environ.get("PYTHONPATH", "").strip()
        if py_path:
            env_args.append(f"--setenv=PYTHONPATH={py_path}")
        try:
            res = subprocess.run(
                [
                    systemd_run,
                    "--user",
                    "--collect",
                    "--quiet",
                    f"--unit={unit_name}",
                    *env_args,
                    "--",
                    *argv,
                ],
                env=_systemctl_env(),
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _git_env() -> dict[str, str]:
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
    return env


def _git(repo_root: Path, *args: str, run_cmd: RunCmdFn = _default_run_cmd, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return run_cmd(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo_root),
            *args,
        ],
        env=_git_env(),
        timeout=timeout,
    )


def _systemctl_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


def _persist_deploy_state(store: StateStore | None, *, sha: str, status: str, error: str = "") -> None:
    if store is None:
        return
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    store.set_flag("runtime_deploy:last_sha", sha)
    store.set_flag("runtime_deploy:last_status", status)
    store.set_flag("runtime_deploy:last_at", now_iso)
    store.set_flag("runtime_deploy:last_error", redact_text(error)[:400] if error else "")


def get_runtime_deploy_status(
    cfg: RuntimeDeployConfig,
    store: StateStore | None = None,
    *,
    run_cmd: RunCmdFn = _default_run_cmd,
) -> dict[str, Any]:
    current_sha = ""
    clean: bool | None = None
    if cfg.runtime_dir is not None and cfg.runtime_dir.is_dir():
        root = cfg.runtime_dir.resolve()
        rev = _git(root, "rev-parse", "--verify", "HEAD", run_cmd=run_cmd, timeout=10)
        if rev.returncode == 0:
            current_sha = rev.stdout.strip()
        st = _git(root, "status", "--porcelain", "--untracked-files=all", run_cmd=run_cmd, timeout=10)
        if st.returncode == 0:
            clean = not bool(st.stdout.strip())
    return {
        "enabled": cfg.enabled,
        "auto_sync_branch": cfg.auto_sync_branch,
        "sync_files_count": len(cfg.sync_files),
        "runtime_dir": str(cfg.runtime_dir) if cfg.runtime_dir is not None else "",
        "remote": cfg.remote,
        "branch": cfg.branch,
        "services": list(cfg.services),
        "current_sha": current_sha,
        "clean": clean,
        "last_sha": (store.get_flag("runtime_deploy:last_sha") or "") if store is not None else "",
        "last_status": (store.get_flag("runtime_deploy:last_status") or "") if store is not None else "",
        "last_deployed_at": (store.get_flag("runtime_deploy:last_at") or "") if store is not None else "",
        "last_error": (store.get_flag("runtime_deploy:last_error") or "") if store is not None else "",
    }


def _run_smoke_check(
    runtime_dir: Path,
    *,
    profiles_dir: Path | None,
    run_cmd: RunCmdFn,
) -> tuple[bool, str]:
    env = {
        "HOME": os.environ.get("HOME", "/tmp"),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(runtime_dir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HUSKY": "0",
    }
    imp = run_cmd(
        [sys.executable, "-B", "-c", _SMOKE_IMPORT_CODE],
        cwd=runtime_dir,
        env=env,
        timeout=30,
    )
    if imp.returncode != 0:
        detail = redact_text((imp.stderr or imp.stdout or "").strip())[:300]
        return False, f"import smoke check failed (rc={imp.returncode}): {detail}"

    if profiles_dir is not None and profiles_dir.is_dir():
        val = run_cmd(
            [
                sys.executable,
                "-B",
                "-m",
                "autofixer.cli",
                "validate-profile",
                "--profiles-dir",
                str(profiles_dir),
            ],
            cwd=runtime_dir,
            env=env,
            timeout=30,
        )
        if val.returncode != 0:
            detail = redact_text((val.stderr or val.stdout or "").strip())[:300]
            return False, f"profile validation smoke check failed (rc={val.returncode}): {detail}"
    return True, ""


def _restart_units(units: tuple[str, ...], *, run_cmd: RunCmdFn) -> tuple[bool, tuple[str, ...], str]:
    restarted: list[str] = []
    env = _systemctl_env()
    for unit in units:
        res = run_cmd(["systemctl", "--user", "restart", unit], env=env, timeout=30)
        if res.returncode != 0:
            detail = redact_text((res.stderr or res.stdout or "").strip())[:240]
            return False, tuple(restarted), f"failed to restart {unit} (rc={res.returncode}): {detail}"
        restarted.append(unit)
    return True, tuple(restarted), ""


def _verify_services_and_health(
    units: tuple[str, ...],
    *,
    health_url: str,
    timeout_s: int,
    run_cmd: RunCmdFn,
    health_probe: HealthProbeFn,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    deadline = time.monotonic() + max(1, timeout_s)
    env = _systemctl_env()
    last_err = "service health verification timed out"
    while True:
        all_active = True
        for unit in units:
            chk = run_cmd(["systemctl", "--user", "is-active", unit], env=env, timeout=10)
            if chk.returncode != 0:
                all_active = False
                last_err = f"service {unit} is not active ({(chk.stdout or chk.stderr or '').strip()})"
                break
        if all_active:
            if not health_url or health_probe(health_url):
                return True, ""
            last_err = f"health endpoint {health_url} did not return 2xx"
        if time.monotonic() >= deadline:
            return False, redact_text(last_err)
        sleep_fn(0.25)


def _emit_deploy_event(
    journal: EventJournal | None,
    *,
    state: str,
    details: dict[str, Any],
) -> None:
    if journal is None:
        return
    journal.emit(
        str(uuid4()),
        "runtime_deploy",
        state,
        details,
        project_id="autofixer-self",
    )


def _validate_sync_destinations(
    root: Path,
    sync_files: tuple[SyncFileSpec, ...],
    *,
    forbidden_roots: tuple[Path, ...] = (),
) -> tuple[bool, str]:
    for spec in sync_files:
        dst_resolved = spec.dst.resolve()
        if dst_resolved == root or dst_resolved.is_relative_to(root):
            return False, f"sync_files dst {spec.dst} must lie outside runtime_dir {root}"
        if dst_resolved.is_dir():
            return False, f"sync_files dst {spec.dst} is a directory"
        for raw_forb in forbidden_roots:
            forb = raw_forb.resolve()
            if dst_resolved == forb or dst_resolved.is_relative_to(forb):
                return False, f"sync_files dst {spec.dst} overlaps forbidden root {forb}"
    return True, ""


def _sync_configured_files(
    root: Path,
    sync_files: tuple[SyncFileSpec, ...],
    *,
    forbidden_roots: tuple[Path, ...] = (),
    best_effort: bool = False,
) -> tuple[bool, tuple[str, ...], str]:
    if not sync_files:
        return True, (), ""
    ok_dst, err_dst = _validate_sync_destinations(root, sync_files, forbidden_roots=forbidden_roots)
    if not ok_dst:
        return False, (), err_dst

    planned: list[tuple[Path, Path]] = []
    for spec in sync_files:
        raw_src = root / spec.src
        if raw_src.is_symlink():
            if best_effort:
                continue
            return False, (), f"sync_files src must not be a symlink: {spec.src}"
        src_resolved = raw_src.resolve()
        if not src_resolved.is_relative_to(root):
            if best_effort:
                continue
            return False, (), f"sync_files src escapes runtime_dir: {spec.src}"
        if not src_resolved.is_file():
            if best_effort:
                continue
            return False, (), f"sync_files src not found or not a regular file: {spec.src}"
        planned.append((src_resolved, spec.dst.resolve()))

    synced: list[str] = []
    for src_resolved, dst_resolved in planned:
        try:
            payload = src_resolved.read_bytes()
            if dst_resolved.is_file() and not dst_resolved.is_symlink():
                try:
                    if dst_resolved.read_bytes() == payload:
                        continue
                except OSError:
                    pass
            dst_resolved.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dst_resolved.parent / f".autofixer-sync-{uuid4().hex[:8]}.tmp"
            try:
                tmp_path.write_bytes(payload)
                os.replace(tmp_path, dst_resolved)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            synced.append(str(dst_resolved))
        except OSError as exc:
            if best_effort:
                continue
            return False, tuple(synced), redact_text(f"failed to sync {src_resolved.name} -> {dst_resolved}: {exc}")[:260]
    return True, tuple(synced), ""


def _rollback_checkout(
    runtime_dir: Path,
    previous_sha: str,
    *,
    services: tuple[str, ...] = (),
    sync_files: tuple[SyncFileSpec, ...] = (),
    forbidden_roots: tuple[Path, ...] = (),
    run_cmd: RunCmdFn = _default_run_cmd,
) -> tuple[bool, str]:
    rst = _git(runtime_dir, "reset", "--hard", previous_sha, run_cmd=run_cmd, timeout=30)
    if rst.returncode != 0:
        detail = redact_text((rst.stderr or rst.stdout or "").strip())[:240]
        return False, f"rollback git reset failed: {detail}"
    if sync_files:
        _sync_configured_files(runtime_dir, sync_files, forbidden_roots=forbidden_roots, best_effort=True)
    if services:
        ok_r, _, err_r = _restart_units(services, run_cmd=run_cmd)
        if not ok_r:
            return False, f"rollback completed in git but restart failed: {err_r}"
    return True, ""


def deploy_runtime_update(
    cfg: RuntimeDeployConfig,
    *,
    store: StateStore | None,
    journal: EventJournal | None,
    state_dir: Path,
    execution_path: Path | None = None,
    profiles_dir: Path | None = None,
    forbidden_roots: tuple[Path, ...] = (),
    dry_run: bool = False,
    actor: str = "system",
    trigger: str = "manual",
    caller_unit: str = "",
    run_cmd: RunCmdFn = _default_run_cmd,
    health_probe: HealthProbeFn = _default_health_probe,
    spawn_detached: SpawnDetachedFn = _default_spawn_detached,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DeployResult:
    """Fast-forward dedicated clean runtime checkout, run smoke checks, restart services, and roll back on failure."""
    if not cfg.enabled:
        return DeployResult(ok=True, status="disabled")
    if cfg.runtime_dir is None:
        err = "runtime.deploy.runtime_dir is not configured"
        _persist_deploy_state(store, sha="", status="failed", error=err)
        _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err})
        return DeployResult(ok=False, status="failed", error=err)

    leases_dir = state_dir / "leases"
    leases_dir.mkdir(parents=True, exist_ok=True)
    lock_path = leases_dir / "runtime-deploy.lock"
    with open(lock_path, "a+") as lock_fd:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        try:
            root = cfg.runtime_dir.resolve()
            if not root.is_dir() or not (root / ".git").exists():
                err = f"runtime_dir is not a git repository: {cfg.runtime_dir}"
                _persist_deploy_state(store, sha="", status="failed", error=err)
                _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err})
                return DeployResult(ok=False, status="failed", clean=False, error=err)

            for raw_forb in forbidden_roots:
                forb = raw_forb.resolve()
                if root == forb or root.is_relative_to(forb) or forb.is_relative_to(root):
                    err = f"runtime_dir {root} overlaps forbidden self-repair sandbox {forb}"
                    _persist_deploy_state(store, sha="", status="failed", error=err)
                    _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err})
                    return DeployResult(ok=False, status="failed", error=err)

            if cfg.sync_files:
                ok_dst, err_dst = _validate_sync_destinations(root, cfg.sync_files, forbidden_roots=forbidden_roots)
                if not ok_dst:
                    if not dry_run:
                        _persist_deploy_state(store, sha="", status="failed", error=err_dst)
                        _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err_dst})
                    return DeployResult(ok=False, status="failed", error=err_dst)

            rev_head = _git(root, "rev-parse", "--verify", "HEAD", run_cmd=run_cmd, timeout=15)
            if rev_head.returncode != 0:
                err = redact_text(f"failed to read runtime HEAD: {(rev_head.stderr or '').strip()}")
                _persist_deploy_state(store, sha="", status="failed", error=err)
                _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err})
                return DeployResult(ok=False, status="failed", error=err)
            previous_sha = rev_head.stdout.strip()

            st = _git(root, "status", "--porcelain", "--untracked-files=all", run_cmd=run_cmd, timeout=15)
            if st.returncode != 0 or st.stdout.strip():
                err = "runtime_dir has uncommitted or untracked files; refusing to mutate"
                if not dry_run:
                    _persist_deploy_state(store, sha=previous_sha, status="failed", error=err)
                    _emit_deploy_event(
                        journal,
                        state="failed",
                        details={"trigger": trigger, "actor": actor, "previous_sha": previous_sha, "error": err},
                    )
                return DeployResult(
                    ok=False,
                    status="failed",
                    previous_sha=previous_sha,
                    clean=False,
                    error=err,
                )

            fetch = _git(root, "fetch", "--no-tags", cfg.remote, cfg.branch, run_cmd=run_cmd, timeout=30)
            if fetch.returncode != 0:
                err = redact_text(f"git fetch {cfg.remote}/{cfg.branch} failed: {(fetch.stderr or fetch.stdout or '').strip()}")[:300]
                if not dry_run:
                    _persist_deploy_state(store, sha=previous_sha, status="failed", error=err)
                    _emit_deploy_event(
                        journal,
                        state="failed",
                        details={"trigger": trigger, "actor": actor, "previous_sha": previous_sha, "error": err},
                    )
                return DeployResult(ok=False, status="failed", previous_sha=previous_sha, error=err)

            rev_target = _git(root, "rev-parse", "--verify", "FETCH_HEAD", run_cmd=run_cmd, timeout=15)
            if rev_target.returncode != 0:
                err = redact_text(f"failed to resolve FETCH_HEAD: {(rev_target.stderr or '').strip()}")
                if not dry_run:
                    _persist_deploy_state(store, sha=previous_sha, status="failed", error=err)
                    _emit_deploy_event(journal, state="failed", details={"trigger": trigger, "actor": actor, "error": err})
                return DeployResult(ok=False, status="failed", previous_sha=previous_sha, error=err)
            target_sha = rev_target.stdout.strip()
            update_available = previous_sha != target_sha

            if dry_run:
                return DeployResult(
                    ok=True,
                    status="dry_run",
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=update_available,
                    clean=True,
                )

            if not update_available:
                ok_sf, synced_files, err_sf = _sync_configured_files(
                    root, cfg.sync_files, forbidden_roots=forbidden_roots
                )
                if not ok_sf:
                    _persist_deploy_state(store, sha=previous_sha, status="failed", error=err_sf)
                    _emit_deploy_event(
                        journal,
                        state="failed",
                        details={"trigger": trigger, "actor": actor, "previous_sha": previous_sha, "error": err_sf},
                    )
                    return DeployResult(
                        ok=False,
                        status="failed",
                        previous_sha=previous_sha,
                        target_sha=target_sha,
                        update_available=False,
                        clean=True,
                        synced_files=synced_files,
                        error=err_sf,
                    )
                _persist_deploy_state(store, sha=previous_sha, status="up_to_date", error="")
                if synced_files:
                    _emit_deploy_event(
                        journal,
                        state="confirmed",
                        details={
                            "trigger": trigger,
                            "actor": actor,
                            "previous_sha": previous_sha,
                            "target_sha": target_sha,
                            "synced_files": list(synced_files),
                        },
                    )
                return DeployResult(
                    ok=True,
                    status="up_to_date",
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=False,
                    clean=True,
                    synced_files=synced_files,
                )

            merge = _git(root, "merge", "--ff-only", "FETCH_HEAD", run_cmd=run_cmd, timeout=30)
            if merge.returncode != 0:
                err = redact_text(f"git merge --ff-only failed: {(merge.stderr or merge.stdout or '').strip()}")[:300]
                _persist_deploy_state(store, sha=previous_sha, status="failed", error=err)
                _emit_deploy_event(
                    journal,
                    state="failed",
                    details={
                        "trigger": trigger,
                        "actor": actor,
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "error": err,
                    },
                )
                return DeployResult(
                    ok=False,
                    status="failed",
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    error=err,
                )

            smoke_ok, smoke_err = _run_smoke_check(root, profiles_dir=profiles_dir, run_cmd=run_cmd)
            if not smoke_ok:
                rolled_back = False
                final_sha = target_sha
                if cfg.rollback_on_failure:
                    rb_ok, rb_err = _rollback_checkout(root, previous_sha, run_cmd=run_cmd)
                    rolled_back = rb_ok
                    if rb_ok:
                        final_sha = previous_sha
                    else:
                        smoke_err = f"{smoke_err}; {rb_err}"
                st_label = "rolled_back" if rolled_back else "failed"
                _persist_deploy_state(store, sha=final_sha, status=st_label, error=smoke_err)
                _emit_deploy_event(
                    journal,
                    state="failed",
                    details={
                        "trigger": trigger,
                        "actor": actor,
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "rolled_back": rolled_back,
                        "error": smoke_err,
                    },
                )
                return DeployResult(
                    ok=False,
                    status=st_label,
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    rolled_back=rolled_back,
                    error=smoke_err,
                )

            ok_sf, synced_files, err_sf = _sync_configured_files(
                root, cfg.sync_files, forbidden_roots=forbidden_roots
            )
            if not ok_sf:
                rolled_back = False
                final_sha = target_sha
                if cfg.rollback_on_failure:
                    rb_ok, rb_err = _rollback_checkout(
                        root,
                        previous_sha,
                        sync_files=cfg.sync_files,
                        forbidden_roots=forbidden_roots,
                        run_cmd=run_cmd,
                    )
                    rolled_back = rb_ok
                    if rb_ok:
                        final_sha = previous_sha
                    else:
                        err_sf = f"{err_sf}; {rb_err}"
                st_label = "rolled_back" if rolled_back else "failed"
                _persist_deploy_state(store, sha=final_sha, status=st_label, error=err_sf)
                _emit_deploy_event(
                    journal,
                    state="failed",
                    details={
                        "trigger": trigger,
                        "actor": actor,
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "rolled_back": rolled_back,
                        "error": err_sf,
                    },
                )
                return DeployResult(
                    ok=False,
                    status=st_label,
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    rolled_back=rolled_back,
                    synced_files=synced_files,
                    error=err_sf,
                )

            deferred = tuple(s for s in cfg.services if caller_unit and s == caller_unit)
            immediate = tuple(s for s in cfg.services if s not in deferred)

            ok_imm, restarted_imm, err_imm = _restart_units(immediate, run_cmd=run_cmd)
            if not ok_imm:
                rolled_back = False
                final_sha = target_sha
                if cfg.rollback_on_failure:
                    rb_ok, rb_err = _rollback_checkout(
                        root,
                        previous_sha,
                        services=restarted_imm,
                        sync_files=cfg.sync_files,
                        forbidden_roots=forbidden_roots,
                        run_cmd=run_cmd,
                    )
                    rolled_back = rb_ok
                    if rb_ok:
                        final_sha = previous_sha
                    else:
                        err_imm = f"{err_imm}; {rb_err}"
                st_label = "rolled_back" if rolled_back else "failed"
                _persist_deploy_state(store, sha=final_sha, status=st_label, error=err_imm)
                _emit_deploy_event(
                    journal,
                    state="failed",
                    details={
                        "trigger": trigger,
                        "actor": actor,
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "rolled_back": rolled_back,
                        "error": err_imm,
                    },
                )
                return DeployResult(
                    ok=False,
                    status=st_label,
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    rolled_back=rolled_back,
                    restarted_services=restarted_imm,
                    synced_files=synced_files,
                    error=err_imm,
                )

            if deferred:
                helper_cmd = [
                    sys.executable,
                    "-B",
                    "-m",
                    "autofixer.cli",
                    "deploy-runtime",
                    "--state-dir",
                    str(state_dir),
                    "--finish-restart",
                    "--previous-sha",
                    previous_sha,
                    "--target-sha",
                    target_sha,
                ]
                if execution_path is not None:
                    helper_cmd.extend(["--execution", str(execution_path)])
                if profiles_dir is not None:
                    helper_cmd.extend(["--profiles-dir", str(profiles_dir)])
                spawn_detached(helper_cmd)
                _persist_deploy_state(store, sha=target_sha, status="scheduled_restart", error="")
                _emit_deploy_event(
                    journal,
                    state="confirmed",
                    details={
                        "trigger": trigger,
                        "actor": actor,
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "restarted_services": list(restarted_imm),
                        "deferred_services": list(deferred),
                        "synced_files": list(synced_files),
                    },
                )
                return DeployResult(
                    ok=True,
                    status="scheduled_restart",
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    clean=True,
                    restarted_services=restarted_imm,
                    deferred_services=deferred,
                    synced_files=synced_files,
                )

            # Synchronous verification path (supervisor / CLI)
            if cfg.services or cfg.health_url:
                healthy, health_err = _verify_services_and_health(
                    cfg.services,
                    health_url=cfg.health_url,
                    timeout_s=cfg.health_timeout_s,
                    run_cmd=run_cmd,
                    health_probe=health_probe,
                    sleep_fn=sleep_fn,
                )
                if not healthy:
                    rolled_back = False
                    final_sha = target_sha
                    if cfg.rollback_on_failure:
                        rb_ok, rb_err = _rollback_checkout(
                            root,
                            previous_sha,
                            services=cfg.services,
                            sync_files=cfg.sync_files,
                            forbidden_roots=forbidden_roots,
                            run_cmd=run_cmd,
                        )
                        rolled_back = rb_ok
                        if rb_ok:
                            final_sha = previous_sha
                        else:
                            health_err = f"{health_err}; {rb_err}"
                    st_label = "rolled_back" if rolled_back else "failed"
                    _persist_deploy_state(store, sha=final_sha, status=st_label, error=health_err)
                    _emit_deploy_event(
                        journal,
                        state="failed",
                        details={
                            "trigger": trigger,
                            "actor": actor,
                            "previous_sha": previous_sha,
                            "target_sha": target_sha,
                            "rolled_back": rolled_back,
                            "error": health_err,
                        },
                    )
                    return DeployResult(
                        ok=False,
                        status=st_label,
                        previous_sha=previous_sha,
                        target_sha=target_sha,
                        update_available=True,
                        rolled_back=rolled_back,
                        restarted_services=restarted_imm,
                        synced_files=synced_files,
                        error=health_err,
                    )

            _persist_deploy_state(store, sha=target_sha, status="deployed", error="")
            _emit_deploy_event(
                journal,
                state="confirmed",
                details={
                    "trigger": trigger,
                    "actor": actor,
                    "previous_sha": previous_sha,
                    "target_sha": target_sha,
                    "restarted_services": list(restarted_imm),
                    "synced_files": list(synced_files),
                },
            )
            return DeployResult(
                ok=True,
                status="deployed",
                previous_sha=previous_sha,
                target_sha=target_sha,
                update_available=True,
                clean=True,
                restarted_services=restarted_imm,
                synced_files=synced_files,
            )
        finally:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)


def finish_deferred_restart(
    cfg: RuntimeDeployConfig,
    *,
    store: StateStore | None,
    journal: EventJournal | None,
    state_dir: Path,
    previous_sha: str,
    target_sha: str,
    run_cmd: RunCmdFn = _default_run_cmd,
    health_probe: HealthProbeFn = _default_health_probe,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DeployResult:
    """Detached helper invoked after HTTP response completes: restarts self_service, verifies health, rolls back on failure."""
    if not cfg.enabled or cfg.runtime_dir is None:
        return DeployResult(ok=False, status="failed", error="runtime deploy is disabled or unconfigured")
    if not _SHA_RE.fullmatch(previous_sha) or not _SHA_RE.fullmatch(target_sha):
        return DeployResult(ok=False, status="failed", error="invalid commit SHA for deferred restart")

    if cfg.restart_delay_s > 0:
        sleep_fn(cfg.restart_delay_s)

    leases_dir = state_dir / "leases"
    leases_dir.mkdir(parents=True, exist_ok=True)
    lock_path = leases_dir / "runtime-deploy.lock"
    with open(lock_path, "a+") as lock_fd:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX)
        try:
            root = cfg.runtime_dir.resolve()
            self_units = tuple(s for s in cfg.services if s == cfg.self_service) or cfg.services
            ok_r, restarted, err_r = _restart_units(self_units, run_cmd=run_cmd)
            if ok_r:
                healthy, health_err = _verify_services_and_health(
                    cfg.services,
                    health_url=cfg.health_url,
                    timeout_s=cfg.health_timeout_s,
                    run_cmd=run_cmd,
                    health_probe=health_probe,
                    sleep_fn=sleep_fn,
                )
            else:
                healthy, health_err = False, err_r

            if healthy:
                _persist_deploy_state(store, sha=target_sha, status="deployed", error="")
                _emit_deploy_event(
                    journal,
                    state="confirmed",
                    details={
                        "trigger": "deferred_restart",
                        "previous_sha": previous_sha,
                        "target_sha": target_sha,
                        "restarted_services": list(restarted),
                    },
                )
                return DeployResult(
                    ok=True,
                    status="deployed",
                    previous_sha=previous_sha,
                    target_sha=target_sha,
                    update_available=True,
                    restarted_services=restarted,
                )

            rolled_back = False
            final_sha = target_sha
            if cfg.rollback_on_failure:
                rb_ok, rb_err = _rollback_checkout(
                    root,
                    previous_sha,
                    services=cfg.services,
                    sync_files=cfg.sync_files,
                    run_cmd=run_cmd,
                )
                rolled_back = rb_ok
                if rb_ok:
                    final_sha = previous_sha
                else:
                    health_err = f"{health_err}; {rb_err}"
            st_label = "rolled_back" if rolled_back else "failed"
            _persist_deploy_state(store, sha=final_sha, status=st_label, error=health_err)
            _emit_deploy_event(
                journal,
                state="failed",
                details={
                    "trigger": "deferred_restart",
                    "previous_sha": previous_sha,
                    "target_sha": target_sha,
                    "rolled_back": rolled_back,
                    "error": health_err,
                },
            )
            return DeployResult(
                ok=False,
                status=st_label,
                previous_sha=previous_sha,
                target_sha=target_sha,
                update_available=True,
                rolled_back=rolled_back,
                restarted_services=restarted,
                error=health_err,
            )
        finally:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
