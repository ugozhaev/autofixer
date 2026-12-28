from pathlib import Path
import subprocess
import tempfile
import unittest

from autofixer.core.runtime_deploy import (
    RuntimeDeployConfig,
    SyncFileSpec,
    deploy_runtime_update,
    finish_deferred_restart,
    get_runtime_deploy_status,
    load_runtime_deploy_config,
)
from autofixer.observability.journal import EventJournal
from autofixer.observability.store import StateStore
from autofixer.vcs.workspace import git_run


def _init_git_pair(root: Path) -> tuple[Path, Path, Path, str]:
    bare = root / "origin.git"
    bare.mkdir()
    git_run(bare, "init", "--bare", "-b", "main")

    seed = root / "seed"
    seed.mkdir()
    git_run(seed, "init", "-b", "main")
    (seed / "autofixer").mkdir(parents=True)
    (seed / "autofixer/__init__.py").write_text("", encoding="utf-8")
    (seed / "autofixer/cli.py").write_text("X = 1\n", encoding="utf-8")
    (seed / "autofixer/control").mkdir(parents=True)
    (seed / "autofixer/control/__init__.py").write_text("", encoding="utf-8")
    (seed / "autofixer/control/service.py").write_text("S = 1\n", encoding="utf-8")
    (seed / "autofixer/workflows").mkdir(parents=True)
    (seed / "autofixer/workflows/__init__.py").write_text("", encoding="utf-8")
    (seed / "autofixer/workflows/engine.py").write_text("E = 1\n", encoding="utf-8")
    (seed / "autofixer/workflows/supervisor.py").write_text("V = 1\n", encoding="utf-8")
    git_run(seed, "add", "-A")
    git_run(seed, "commit", "-m", "init")
    git_run(seed, "remote", "add", "origin", str(bare))
    git_run(seed, "push", "origin", "main")
    sha1 = git_run(seed, "rev-parse", "HEAD").decode().strip()

    runtime = root / "runtime"
    git_run(root, "clone", "-b", "main", str(bare), str(runtime))
    return bare, seed, runtime, sha1


def _push_commit(seed: Path, rel: str, content: str, msg: str = "update") -> str:
    target = seed / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git_run(seed, "add", rel)
    git_run(seed, "commit", "-m", msg)
    git_run(seed, "push", "origin", "main")
    return git_run(seed, "rev-parse", "HEAD").decode().strip()


class TestRuntimeDeploy(unittest.TestCase):
    def test_load_config_validation_and_disabled_default(self):
        cfg = load_runtime_deploy_config({})
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.auto_sync_branch)
        self.assertEqual(cfg.sync_files, ())
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"services": ["bad;rm -rf /"]}}})
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"branch": "../main"}}})
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"health_url": "file:///etc/passwd"}}})
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"sync_files": [{"src": "../escape.js", "dst": "/tmp/x.js"}]}}})
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"sync_files": [{"src": "/abs/file.js", "dst": "/tmp/x.js"}]}}})
        with self.assertRaises(ValueError):
            load_runtime_deploy_config({"runtime": {"deploy": {"sync_files": [{"src": "clients/a.js", "dst": "/tmp/dir/"}]}}})

        ok_cfg = load_runtime_deploy_config(
            {
                "runtime": {
                    "deploy": {
                        "enabled": True,
                        "auto_sync_branch": True,
                        "sync_files": [{"src": "clients/mod/main.js", "dst": "/tmp/mod/main.js"}],
                    }
                }
            }
        )
        self.assertTrue(ok_cfg.auto_sync_branch)
        self.assertEqual(len(ok_cfg.sync_files), 1)
        self.assertEqual(ok_cfg.sync_files[0].src, "clients/mod/main.js")

    def test_dry_run_up_to_date_fast_forward_and_detached_self_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, seed, runtime, sha1 = _init_git_pair(root)
            state_dir = root / "state"
            store = StateStore(state_dir / "state.db")
            try:
                journal = EventJournal(store, component="control")
                cfg = RuntimeDeployConfig(
                    enabled=True,
                    runtime_dir=runtime,
                    remote="origin",
                    branch="main",
                    services=("autofixer-control.service", "autofixer-telegram.service"),
                    self_service="autofixer-control.service",
                    health_url="http://127.0.0.1:8420/openapi.json",
                    health_timeout_s=2,
                    restart_delay_s=0.0,
                )

                # Already up to date -> idempotent, zero restarts
                calls: list[list[str]] = []

                def _fake_cmd(argv, *, cwd=None, env=None, timeout=30):
                    if argv[0] == "systemctl":
                        calls.append(list(argv))
                        return subprocess.CompletedProcess(argv, 0, "active\n", "")
                    return subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, check=False, timeout=timeout)

                res0 = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir, run_cmd=_fake_cmd)
                self.assertTrue(res0.ok)
                self.assertEqual(res0.status, "up_to_date")
                self.assertEqual(calls, [])

                # Push a new valid commit and test dry-run first
                sha2 = _push_commit(seed, "autofixer/cli.py", "X = 2\n", "fix bug")
                dry = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir, dry_run=True, run_cmd=_fake_cmd)
                self.assertTrue(dry.ok)
                self.assertEqual(dry.status, "dry_run")
                self.assertTrue(dry.update_available)
                self.assertEqual(dry.previous_sha, sha1)
                self.assertEqual(dry.target_sha, sha2)
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha1)

                # Trigger from inside autofixer-control.service -> restarts telegram immediately & spawns detached helper for control
                spawned: list[list[str]] = []
                res = deploy_runtime_update(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    caller_unit="autofixer-control.service",
                    run_cmd=_fake_cmd,
                    spawn_detached=lambda cmd: spawned.append(list(cmd)),
                )
                self.assertTrue(res.ok)
                self.assertEqual(res.status, "scheduled_restart")
                self.assertEqual(res.restarted_services, ("autofixer-telegram.service",))
                self.assertEqual(res.deferred_services, ("autofixer-control.service",))
                self.assertEqual(len(spawned), 1)
                self.assertIn("--finish-restart", spawned[0])
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha2)

                # Detached helper finishes restart and passes health probe
                fin = finish_deferred_restart(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    previous_sha=sha1,
                    target_sha=sha2,
                    run_cmd=_fake_cmd,
                    health_probe=lambda _url: True,
                    sleep_fn=lambda _s: None,
                )
                self.assertTrue(fin.ok)
                self.assertEqual(fin.status, "deployed")
                st = get_runtime_deploy_status(cfg, store)
                self.assertEqual(st["current_sha"], sha2)
                self.assertEqual(st["last_status"], "deployed")
                self.assertTrue(st["clean"])
            finally:
                store.close()

    def test_dirty_tree_forbidden_root_and_non_ff_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, seed, runtime, sha1 = _init_git_pair(root)
            state_dir = root / "state"
            store = StateStore(state_dir / "state.db")
            try:
                journal = EventJournal(store, component="control")
                cfg = RuntimeDeployConfig(enabled=True, runtime_dir=runtime, remote="origin", branch="main")

                # Overlapping self_repair sandbox rejected
                r_forb = deploy_runtime_update(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    forbidden_roots=(runtime,),
                )
                self.assertFalse(r_forb.ok)
                self.assertIn("overlaps forbidden", r_forb.error)

                # Dirty runtime_dir rejected
                (runtime / "dirty.txt").write_text("wip\n", encoding="utf-8")
                r_dirty = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir)
                self.assertFalse(r_dirty.ok)
                self.assertFalse(r_dirty.clean)
                (runtime / "dirty.txt").unlink()

                # Diverged local commit -> ff-only rejected without force reset
                (runtime / "local.txt").write_text("diverged\n", encoding="utf-8")
                git_run(runtime, "add", "local.txt")
                git_run(runtime, "commit", "-m", "local divergence")
                local_sha = git_run(runtime, "rev-parse", "HEAD").decode().strip()
                _push_commit(seed, "autofixer/cli.py", "X = 9\n", "remote move")

                r_ff = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir)
                self.assertFalse(r_ff.ok)
                self.assertEqual(r_ff.status, "failed")
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), local_sha)
                self.assertNotEqual(local_sha, sha1)
            finally:
                store.close()

    def test_smoke_check_failure_and_post_restart_health_failure_roll_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, seed, runtime, sha1 = _init_git_pair(root)
            state_dir = root / "state"
            store = StateStore(state_dir / "state.db")
            try:
                journal = EventJournal(store, component="control")
                cfg = RuntimeDeployConfig(
                    enabled=True,
                    runtime_dir=runtime,
                    remote="origin",
                    branch="main",
                    services=("autofixer-control.service",),
                    health_url="http://127.0.0.1:8420/openapi.json",
                    health_timeout_s=1,
                    restart_delay_s=0.0,
                    rollback_on_failure=True,
                )

                # 1) Syntax error in pushed commit fails smoke-check and rolls back BEFORE any restart
                _push_commit(seed, "autofixer/cli.py", "def broken(:\n", "syntax error")
                restarts: list[str] = []

                def _fake_cmd(argv, *, cwd=None, env=None, timeout=30):
                    if argv[0] == "systemctl":
                        if argv[2] == "restart":
                            restarts.append(argv[3])
                        return subprocess.CompletedProcess(argv, 0, "active\n", "")
                    return subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, check=False, timeout=timeout)

                r_smoke = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir, run_cmd=_fake_cmd)
                self.assertFalse(r_smoke.ok)
                self.assertEqual(r_smoke.status, "rolled_back")
                self.assertTrue(r_smoke.rolled_back)
                self.assertEqual(restarts, [])
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha1)

                # 2) Valid commit that fails post-restart health probe rolls back to sha1 and restarts again
                sha_good = _push_commit(seed, "autofixer/cli.py", "X = 3\n", "valid syntax")
                r_health = deploy_runtime_update(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    run_cmd=_fake_cmd,
                    health_probe=lambda _url: False,
                    sleep_fn=lambda _s: None,
                )
                self.assertFalse(r_health.ok)
                self.assertEqual(r_health.status, "rolled_back")
                self.assertTrue(r_health.rolled_back)
                self.assertEqual(r_health.target_sha, sha_good)
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha1)
                self.assertEqual(len(restarts), 2)  # initial restart + rollback restart
                self.assertEqual(store.get_flag("runtime_deploy:last_status"), "rolled_back")
                self.assertEqual(store.get_flag("runtime_deploy:last_sha"), sha1)
            finally:
                store.close()

    def test_sync_files_atomic_copy_up_to_date_drift_rollback_and_safety_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, seed, runtime, _sha1 = _init_git_pair(root)
            sha_v1 = _push_commit(seed, "clients/panel/main.js", "// v1\n", "add mod v1")
            git_run(runtime, "pull", "--ff-only", "origin", "main")
            self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha_v1)

            state_dir = root / "state"
            store = StateStore(state_dir / "state.db")
            ext_dst = root / "external-mods" / "main.js"
            try:
                journal = EventJournal(store, component="control")

                def _fake_cmd(argv, *, cwd=None, env=None, timeout=30):
                    if argv[0] == "systemctl":
                        return subprocess.CompletedProcess(argv, 0, "active\n", "")
                    return subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True, check=False, timeout=timeout)

                # 1) dst inside runtime_dir is rejected before any mutation
                bad_dst_cfg = RuntimeDeployConfig(
                    enabled=True,
                    runtime_dir=runtime,
                    sync_files=(SyncFileSpec(src="clients/panel/main.js", dst=runtime / "copy.js"),),
                )
                r_bad = deploy_runtime_update(bad_dst_cfg, store=store, journal=journal, state_dir=state_dir, run_cmd=_fake_cmd)
                self.assertFalse(r_bad.ok)
                self.assertIn("outside runtime_dir", r_bad.error)

                # 2) Valid sync_files repairs missing dst even on up_to_date, and second run is no-op
                cfg = RuntimeDeployConfig(
                    enabled=True,
                    auto_sync_branch=True,
                    runtime_dir=runtime,
                    services=("autofixer-control.service",),
                    health_url="http://127.0.0.1:8420/openapi.json",
                    health_timeout_s=1,
                    restart_delay_s=0.0,
                    rollback_on_failure=True,
                    sync_files=(SyncFileSpec(src="clients/panel/main.js", dst=ext_dst),),
                )
                r_up1 = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir, run_cmd=_fake_cmd)
                self.assertTrue(r_up1.ok)
                self.assertEqual(r_up1.status, "up_to_date")
                self.assertEqual(r_up1.synced_files, (str(ext_dst.resolve()),))
                self.assertEqual(ext_dst.read_text(encoding="utf-8"), "// v1\n")

                r_up2 = deploy_runtime_update(cfg, store=store, journal=journal, state_dir=state_dir, run_cmd=_fake_cmd)
                self.assertTrue(r_up2.ok)
                self.assertEqual(r_up2.synced_files, ())

                # 3) Push v2 and deploy -> dst updates to v2
                sha_v2 = _push_commit(seed, "clients/panel/main.js", "// v2\n", "update mod v2")
                r_v2 = deploy_runtime_update(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    run_cmd=_fake_cmd,
                    health_probe=lambda _url: True,
                    sleep_fn=lambda _s: None,
                )
                self.assertTrue(r_v2.ok)
                self.assertEqual(r_v2.status, "deployed")
                self.assertEqual(r_v2.target_sha, sha_v2)
                self.assertEqual(r_v2.synced_files, (str(ext_dst.resolve()),))
                self.assertEqual(ext_dst.read_text(encoding="utf-8"), "// v2\n")

                # 4) Push v3 that fails health check -> rollback restores runtime AND ext_dst back to v2
                _push_commit(seed, "clients/panel/main.js", "// v3-bad\n", "update mod v3")
                r_rb = deploy_runtime_update(
                    cfg,
                    store=store,
                    journal=journal,
                    state_dir=state_dir,
                    run_cmd=_fake_cmd,
                    health_probe=lambda _url: False,
                    sleep_fn=lambda _s: None,
                )
                self.assertFalse(r_rb.ok)
                self.assertEqual(r_rb.status, "rolled_back")
                self.assertEqual(git_run(runtime, "rev-parse", "HEAD").decode().strip(), sha_v2)
                self.assertEqual(ext_dst.read_text(encoding="utf-8"), "// v2\n")

                st = get_runtime_deploy_status(cfg, store)
                self.assertTrue(st["auto_sync_branch"])
                self.assertEqual(st["sync_files_count"], 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
