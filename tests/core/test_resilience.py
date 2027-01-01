"""Unit tests for core error classification, transient retries, backoff flags, and hook infra detection."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
import unittest
import urllib.error

from autofixer.core.resilience import (
    clear_backoff_flag,
    classify_error,
    compute_backoff_seconds,
    is_backoff_active,
    read_backoff_flag,
    record_backoff_failure,
    retry_transient,
)
from autofixer.observability.store import StateStore
from autofixer.workflows.hooks import run_external_check_hook


def _http_err(code: int, msg: str = "err") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid/api", code, msg, {}, BytesIO(b"{}"))  # type: ignore[arg-type]


class TestResilienceCore(unittest.TestCase):
    def test_classify_error_transient_infra_signals(self):
        self.assertEqual(classify_error(TimeoutError("timed out")), "transient_infra")
        self.assertEqual(classify_error(ConnectionResetError("reset")), "transient_infra")
        self.assertEqual(classify_error(urllib.error.URLError("timed out")), "transient_infra")
        self.assertEqual(classify_error(_http_err(503, "Service Unavailable")), "transient_infra")
        self.assertEqual(classify_error(_http_err(429, "Too Many Requests")), "transient_infra")
        self.assertEqual(classify_error(subprocess.TimeoutExpired(["git"], 60)), "transient_infra")
        self.assertEqual(classify_error(text="SSH staging verify failed (rc=255)", returncode=255), "transient_infra")
        self.assertEqual(classify_error(text="Temporary failure in name resolution"), "transient_infra")
        self.assertEqual(classify_error(text="host busy", infra_flag=True), "transient_infra")
        self.assertEqual(
            classify_error(OSError("agy exited with status 1:"), llm_context=True),
            "transient_infra",
        )
        self.assertEqual(
            classify_error(OSError("author container failed (rc=1): model overloaded"), llm_context=True),
            "transient_infra",
        )
        self.assertEqual(
            classify_error(OSError("codex did not return a valid result"), llm_context=True),
            "transient_infra",
        )
        self.assertEqual(
            classify_error(
                OSError("agy exited with status 3: upgrade your subscription to increase your limits. Resets in 56h0m31s."),
                llm_context=True,
            ),
            "transient_infra",
        )

    def test_classify_error_auth_expired_in_llm_context(self):
        self.assertEqual(
            classify_error(OSError("401 Unauthorized: invalid_api_key"), llm_context=True),
            "auth_expired",
        )
        self.assertEqual(
            classify_error(text="token expired, login required", llm_context=True),
            "auth_expired",
        )
        self.assertEqual(
            classify_error(text="insufficient_quota on billing account", llm_context=True),
            "auth_expired",
        )

    def test_classify_error_permanent_signals(self):
        self.assertEqual(classify_error(_http_err(400, "Bad Request")), "permanent")
        self.assertEqual(classify_error(_http_err(403, "Forbidden")), "permanent")
        self.assertEqual(classify_error(_http_err(404, "Not Found")), "permanent")
        self.assertEqual(classify_error(_http_err(422, "Unprocessable")), "permanent")
        self.assertEqual(classify_error(text="PHPUnit failed: 1 assertion error", returncode=1), "permanent")
        self.assertEqual(classify_error(text="Merge conflict in app/foo.php"), "permanent")

    def test_retry_transient_retries_network_but_not_permanent(self):
        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky() -> str:
            calls["n"] += 1
            if calls["n"] < 3:
                raise urllib.error.URLError("timed out")
            return "ok"

        self.assertEqual(retry_transient(flaky, max_attempts=3, delays=(0.5, 1.5), sleep_fn=sleeps.append), "ok")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.5])

        perm_calls = {"n": 0}

        def bad_req() -> str:
            perm_calls["n"] += 1
            raise _http_err(400, "Bad Request")

        with self.assertRaises(urllib.error.HTTPError):
            retry_transient(bad_req, max_attempts=3, delays=(0.5, 1.5), sleep_fn=sleeps.append)
        self.assertEqual(perm_calls["n"], 1)

    def test_exponential_backoff_flags_cap_at_30m_and_clear(self):
        self.assertEqual(compute_backoff_seconds(1), 120)
        self.assertEqual(compute_backoff_seconds(2), 300)
        self.assertEqual(compute_backoff_seconds(3), 900)
        self.assertEqual(compute_backoff_seconds(4), 1800)
        self.assertEqual(compute_backoff_seconds(25), 1800)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
                rec1 = record_backoff_failure(store, "infra_backoff:p1:T-1", reason="vpn down", now=now)
                self.assertEqual(rec1["attempts"], 1)
                self.assertTrue(is_backoff_active(store, "infra_backoff:p1:T-1", now=now + timedelta(seconds=60)))
                self.assertFalse(is_backoff_active(store, "infra_backoff:p1:T-1", now=now + timedelta(seconds=121)))

                rec2 = record_backoff_failure(store, "infra_backoff:p1:T-1", reason="vpn still down", now=now + timedelta(minutes=3))
                self.assertEqual(rec2["attempts"], 2)
                self.assertIsNotNone(read_backoff_flag(store, "infra_backoff:p1:T-1"))

                clear_backoff_flag(store, "infra_backoff:p1:T-1")
                self.assertIsNone(read_backoff_flag(store, "infra_backoff:p1:T-1"))
                self.assertFalse(is_backoff_active(store, "infra_backoff:p1:T-1", now=now))
            finally:
                store.close()

    def test_external_hook_detects_explicit_and_implicit_infra_errors(self):
        # Explicit infra_error=true JSON verdict
        r_exp = run_external_check_hook(
            'python3 -c \'import json; print(json.dumps({"ok": False, "infra_error": True, "summary": "staging locked"}))\' && exit 1',
            {"task_key": "T-1"},
        )
        self.assertFalse(r_exp.ok)
        self.assertTrue(r_exp.infra_error)

        # Timeout auto-marks infra_error=True
        r_to = run_external_check_hook("sleep 2", {"task_key": "T-1"}, timeout_s=1)
        self.assertFalse(r_to.ok)
        self.assertTrue(r_to.timed_out)
        self.assertTrue(r_to.infra_error)

        # SSH transport rc=255 auto-marks infra_error=True
        r_ssh = run_external_check_hook("echo 'ssh: connect to host example port 22: Connection timed out' >&2; exit 255", {"task_key": "T-1"})
        self.assertFalse(r_ssh.ok)
        self.assertTrue(r_ssh.infra_error)

        # Ordinary code/test failure keeps infra_error=False
        r_code = run_external_check_hook(
            'python3 -c \'import json; print(json.dumps({"ok": False, "summary": "PHPUnit failed: 1 failure"}))\' && exit 1',
            {"task_key": "T-1"},
        )
        self.assertFalse(r_code.ok)
        self.assertFalse(r_code.infra_error)

    def test_build_unified_diff_handles_missing_trailing_newline_for_git_apply(self):
        from autofixer.vcs.patch import build_unified_diff
        from autofixer.vcs.workspace import git_run

        orig = {"web": {"a.php": "<?php\nreturn 1;"}}
        changed = {
            "web": {
                "a.php": "<?php\nreturn 2;",
                "b.php": "<?php\nreturn 3;\n",
            }
        }
        ud = build_unified_diff(orig, changed)
        # Every file header must start at column 0 (never glued onto previous file's last line)
        for line in ud.splitlines():
            if "--- a/" in line:
                self.assertTrue(line.startswith("--- a/"), f"glued diff header: {line!r}")
        self.assertIn("\\ No newline at end of file", ud)

        # Verify real `git apply --check` applies the repo-scoped diff cleanly
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git_run(repo, "init", "-b", "main")
            (repo / "a.php").write_text("<?php\nreturn 1;", encoding="utf-8")
            git_run(repo, "add", "-A")
            git_run(repo, "commit", "-m", "init")
            scoped = ud.replace("--- a/web/", "--- a/").replace("+++ b/web/", "+++ b/").replace("--- a/b.php", "--- /dev/null")
            proc = subprocess.run(
                ["git", "-C", str(repo), "apply", "--check", "-"],
                input=scoped,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ui_verification_policy_path_matching_and_hook_screenshots_containment(self):
        from autofixer.core.profiles import load_profile
        from autofixer.workflows.hooks import match_ui_files, validate_hook_screenshots

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            prof_file = root / "ui.toml"
            prof_file.write_text(
                f'schema_version = 1\n[project]\nid = "p-ui"\n'
                f'[project.autonomy]\nauto_merge = "safe"\n'
                f'ui_path_patterns = ["**/view/**", "**/*.js", "**/*.css"]\n'
                f'ui_stage_verify_cmd = "echo ok"\n'
                f'ui_post_merge_cmd = "echo ok"\n'
                f'ui_verify_timeout_s = 120\n'
                f'ui_post_merge_delay_min = 10\n'
                f'ui_post_merge_always = true\n'
                f'ui_post_merge_hard_gate = false\n'
                f'[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                f'[repos.web]\npath = "{repo_dir}"\n',
                encoding="utf-8",
            )
            prof = load_profile(prof_file)
            self.assertEqual(prof.autonomy.ui_path_patterns, ("**/view/**", "**/*.js", "**/*.css"))
            self.assertEqual(prof.autonomy.ui_stage_verify_cmd, "echo ok")
            self.assertEqual(prof.autonomy.ui_post_merge_cmd, "echo ok")
            self.assertEqual(prof.autonomy.ui_verify_timeout_s, 120)
            self.assertEqual(prof.autonomy.ui_post_merge_delay_min, 10)
            self.assertTrue(prof.autonomy.ui_post_merge_always)
            self.assertFalse(prof.autonomy.ui_post_merge_hard_gate)

            # Invalid timeout > 600 rejected
            bad_to = root / "bad_to.toml"
            bad_to.write_text(
                f'schema_version = 1\n[project]\nid = "p-bad"\n[project.autonomy]\nui_verify_timeout_s = 999\n'
                f'[tracker]\nboard_id = "b1"\ntype = "memory"\n[repos.web]\npath = "{repo_dir}"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(bad_to)

            # match_ui_files supports dict[repo, list] and flat list, skips backend-only files
            self.assertEqual(
                match_ui_files({"node3": ["lib/Worker.php"]}, prof.autonomy.ui_path_patterns),
                [],
            )
            self.assertEqual(
                match_ui_files(
                    {"web": ["app/lib/Service.php", "app/view/tools/vk/55.php", "template/app/js/nav.js"]},
                    prof.autonomy.ui_path_patterns,
                ),
                ["web/app/view/tools/vk/55.php", "web/template/app/js/nav.js"],
            )

            # Screenshot containment: valid PNG passes, traversal / symlink / non-image / >5MB rejected
            sdir = root / "shots"
            sdir.mkdir()
            good_png = sdir / "fail_1.png"
            good_png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            outside = root / "outside.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\noutside")
            sym_png = sdir / "sym.png"
            sym_png.symlink_to(outside)
            bad_ext = sdir / "notes.txt"
            bad_ext.write_text("hi", encoding="utf-8")
            big_png = sdir / "huge.png"
            big_png.write_bytes(b"\x00" * (5 * 1024 * 1024 + 10))
            sub_dir = sdir / "nested"
            sub_dir.mkdir()
            (sub_dir / "nested.png").write_bytes(b"\x89PNG\r\n\x1a\nnested")

            kept = validate_hook_screenshots(
                ["fail_1.png", "nested/nested.png", "../outside.png", "sym.png", "notes.txt", "huge.png", str(outside)],
                sdir,
            )
            self.assertEqual(kept, ("fail_1.png",))

            sym_root = root / "shots_link"
            sym_root.symlink_to(sdir)
            self.assertEqual(validate_hook_screenshots(["fail_1.png"], sym_root), ())

            # run_external_check_hook parses auth_expired, skipped, and validated screenshots
            r_auth = run_external_check_hook(
                'python3 -c \'import json; print(json.dumps({"ok": False, "auth_expired": True, "summary": "redirected to login"}))\' && exit 1',
                {"task_key": "UI-1"},
                screenshots_dir=sdir,
            )
            self.assertFalse(r_auth.ok)
            self.assertTrue(r_auth.auth_expired)
            self.assertTrue(r_auth.infra_error)

            r_skip = run_external_check_hook(
                'python3 -c \'import json; print(json.dumps({"ok": True, "skipped": True, "summary": "staging diverged", "screenshots": ["fail_1.png", "../outside.png"]}))\'',
                {"task_key": "UI-1"},
                screenshots_dir=sdir,
            )
            self.assertTrue(r_skip.ok)
            self.assertTrue(r_skip.skipped)
            self.assertEqual(r_skip.screenshots, ("fail_1.png",))


if __name__ == "__main__":
    unittest.main()
