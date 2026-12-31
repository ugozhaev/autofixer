import io
import json
from pathlib import Path
import tempfile
import unittest

from autofixer.core.json_utils import canonical, digest, loads_strict
from autofixer.core.profiles import load_profile, load_profiles_dir, profile_json_schema, validate_profile_dict
from autofixer.core.receipts import ReceiptStore, finish_material, require_access, task_fingerprint
from autofixer.core.security import contains_sensitive, is_forbidden_path, redact_text, redact_value, validate_source_text


class TestProfilesAndSecurity(unittest.TestCase):
    def test_example_profiles_load_cleanly(self):
        root = Path(__file__).resolve().parents[2]
        single = load_profile(root / "examples/profile.single-repo.toml")
        multi = load_profile(root / "examples/profile.multi-repo.toml")
        self.assertEqual(single.id, "sample-service")
        self.assertEqual(tuple(single.repos), ("app",))
        self.assertEqual(multi.id, "commerce-suite")
        self.assertEqual(set(multi.repos), {"api", "web"})
        self.assertEqual(multi.cross_repo.merge_order, ("api", "web"))
        schema = profile_json_schema()
        self.assertEqual(schema["properties"]["schema_version"]["const"], 1)

    def test_profile_rejects_traversal_symlink_and_profile_inside_target_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repo"
            repo_dir.mkdir()
            inside_profile = repo_dir / "evil.toml"
            inside_profile.write_text(
                f"""
schema_version = 1
[project]
id = "demo"
[tracker]
board_id = "b1"
type = "github"
[repos.main]
path = "{repo_dir}"
edit_paths = ["src/**"]
""",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(inside_profile)

            link = base / "link.toml"
            link.symlink_to(inside_profile)
            with self.assertRaises(ValueError):
                load_profile(link)

            with self.assertRaises(ValueError):
                validate_profile_dict(
                    {
                        "schema_version": 1,
                        "project": {"id": "demo"},
                        "tracker": {"board_id": "b1", "type": "github"},
                        "repos": {"app": {"path": str(repo_dir), "read_paths": ["../escape.py"]}},
                    }
                )

            minimal = validate_profile_dict(
                {
                    "schema_version": 1,
                    "project": {"id": "minimal"},
                    "tracker": {"board_id": "b1", "type": "vibe", "project": "DEMO", "assignee": "me"},
                    "repos": {"app": {"path": str(repo_dir)}},
                }
            )
            self.assertEqual(minimal.tracker.assignee, "me")
            self.assertEqual(minimal.repos["app"].read_paths, ("**",))

    def test_profiles_dir_rejects_duplicate_project_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "target"
            repo_dir.mkdir()
            pdir = base / "profiles"
            pdir.mkdir()
            body = f"""
schema_version = 1
[project]
id = "dup"
[tracker]
board_id = "b1"
type = "github"
[repos.app]
path = "{repo_dir}"
edit_paths = ["src/**"]
"""
            (pdir / "a.toml").write_text(body, encoding="utf-8")
            (pdir / "b.toml").write_text(body, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_profiles_dir(pdir)

    def test_profiles_dir_loads_contour_subdirectories_and_skips_channels_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "profiles"
            (pdir / "org-a").mkdir(parents=True)
            (pdir / "org-b").mkdir(parents=True)
            (pdir / "org-a" / ".git").mkdir()
            (pdir / "org-a" / "svc-a.toml").write_text(
                'schema_version = 1\n[project]\nid = "svc-a"\n[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                '[repos.app]\npath = "/srv/repos/svc-a"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            (pdir / "org-a" / "channels.toml").write_text(
                '[[telegram.channels]]\nid = "ch-a"\nchat_id = "-1001"\nproject_id = "svc-a"\n',
                encoding="utf-8",
            )
            (pdir / "org-b" / "svc-b.toml").write_text(
                'schema_version = 1\n[project]\nid = "svc-b"\n[tracker]\nboard_id = "b2"\ntype = "memory"\n'
                '[repos.app]\npath = "/srv/repos/svc-b"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            loaded = load_profiles_dir(pdir)
            self.assertEqual([p.id for p in loaded], ["svc-a", "svc-b"])

            from autofixer.messengers.channels import load_channel_rules_from_profiles_dir
            channels = load_channel_rules_from_profiles_dir(pdir)
            self.assertEqual([c.id for c in channels], ["ch-a"])

    def test_security_redacts_secrets_and_pii_while_preserving_hashes(self):
        sha = "a" * 64
        self.assertFalse(contains_sensitive(f"commit {sha} ok"))
        self.assertTrue(contains_sensitive("Authorization: Bearer sk-1234567890abcdef"))
        self.assertTrue(contains_sensitive("call +7 (999) 123-45-67"))
        self.assertTrue(contains_sensitive("email user@example.com"))
        self.assertTrue(contains_sensitive({"api_token": "plain"}))

        redacted = redact_text("token=mysecret123 user@example.com +7 999 123-45-67")
        self.assertNotIn("mysecret123", redacted)
        self.assertNotIn("user@example.com", redacted)
        self.assertNotIn("123-45-67", redacted)
        self.assertEqual(redact_text("chat_id=-1001234567890 user_id=286852125"), "chat_id=-1001234567890 user_id=286852125")
        self.assertEqual(redact_text("created_at=1797798463 ended_at=1797798587"), "created_at=1797798463 ended_at=1797798587")
        self.assertFalse(contains_sensitive("created_at=1797798463"))
        self.assertFalse(contains_sensitive("msg #1234 (2026-09-15) on node 192.168.10.123"))
        self.assertEqual(redact_text("msg #1234 (2026-09-15) on node 192.168.10.123"), "msg #1234 (2026-09-15) on node 192.168.10.123")
        self.assertTrue(contains_sensitive("phone 89991234567"))

        nested = redact_value({"password": "xyz", "note": "Bearer ghp_1234567890abcdef1234"})
        self.assertEqual(nested["password"], "[REDACTED]")
        self.assertNotIn("ghp_", nested["note"])

        # Source validation rejects only binary/null bytes, never benign code literals.
        validate_source_text("api_key = 'secret123'")
        validate_source_text("'token' => 'ANONYM'", context_path="web/SupportLogs.php")
        validate_source_text("token = Path('/run/auth')\nheaders = {'Authorization': 'Bearer ' + token}\n")
        with self.assertRaises(ValueError) as cm:
            validate_source_text("bad\x00binary", context_path="core/bin.dat")
        self.assertIn("core/bin.dat", str(cm.exception))
        self.assertTrue(is_forbidden_path(".git/config"))
        self.assertTrue(is_forbidden_path("a/../b.py"))
        self.assertTrue(is_forbidden_path("config/.env.prod"))
        self.assertFalse(is_forbidden_path("src/app/service.py"))

    def test_strict_json_and_receipts_quarantine(self):
        with self.assertRaises(ValueError):
            loads_strict('{"a": 1, "a": 2}')
        with self.assertRaises(ValueError):
            loads_strict('{"x": NaN}')
        self.assertEqual(digest({"b": 1, "a": 2}), digest({"a": 2, "b": 1}))
        self.assertEqual(canonical({"b": 1, "a": 2}), b'{"a":2,"b":1}')

        with tempfile.TemporaryDirectory() as tmp:
            store = ReceiptStore(Path(tmp) / "proj.json")
            fp = task_fingerprint("Fix crash", "Null pointer", ["bug"])
            store.write({"status": "claimed", "key": "PROJ-1", "fingerprint": fp, "bases": {"api": "a" * 40}})
            loaded = store.read()
            self.assertEqual(loaded["schema_version"], 2)
            self.assertEqual(loaded["bases"]["api"], "a" * 40)

            store.quarantine("PROJ-1", loaded, "base_changed")
            self.assertTrue(store.is_quarantined("PROJ-1"))
            self.assertTrue(store.release_quarantine("PROJ-1"))
            self.assertFalse(store.is_quarantined("PROJ-1"))

            mat = Path(tmp) / "mat"
            finish_material(mat)
            require_access(mat)

            # Parent path occupied by a regular file raises a clear OSError
            stray_file = Path(tmp) / "receipts_file"
            stray_file.write_text("{}", encoding="utf-8")
            bad_store = ReceiptStore(stray_file / "proj.json")
            with self.assertRaises(OSError) as bad_cm:
                bad_store.write({"status": "claimed"})
            self.assertIn("occupied by a non-directory file", str(bad_cm.exception))

    def test_backlog_policy_defaults_and_validation(self):
        single = load_profile(Path(__file__).resolve().parents[2] / "examples/profile.single-repo.toml")
        self.assertEqual(single.backlog.stale_after_days, 14)
        self.assertIn("Epic", single.backlog.skip_task_types)
        self.assertIn("**/migrations/**", single.autonomy.require_human_merge_paths)
        self.assertEqual(single.tracker.done, "closed")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.toml"
            p.write_text(
                'schema_version = 1\n[project]\nid = "p1"\n[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                '[repos.app]\npath = "/tmp"\nedit_paths = ["src/**"]\n'
                '[backlog]\nstale_after_days = 0\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(p)

            dup = Path(tmp) / "dup_col.toml"
            dup.write_text(
                'schema_version = 1\n[project]\nid = "p2"\n[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                'todo = "TO DO"\nprogress = "TO DO"\nreview = "CODE REVIEW"\nrework = "REWORK"\n'
                '[repos.app]\npath = "/tmp"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(dup)

            bad_sprint = Path(tmp) / "bad_sprint.toml"
            bad_sprint.write_text(
                'schema_version = 1\n[project]\nid = "p3"\n[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                '[repos.app]\npath = "/tmp"\nedit_paths = ["src/**"]\n'
                '[sprint]\nmin_active_tasks = 12\nmax_active_tasks = 5\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(bad_sprint)

    def test_tracker_done_column_defaults_and_conflict_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            prof_dir = Path(tmp) / "profiles"
            repo_dir.mkdir()
            prof_dir.mkdir()
            p_vibe = prof_dir / "vibe.toml"
            p_vibe.write_text(
                f'schema_version = 1\n[project]\nid = "pv"\n[tracker]\nboard_id = "bv"\ntype = "vibe"\nproject = "DEMO"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            self.assertEqual(load_profile(p_vibe).tracker.done, "DONE")

            p_gh = prof_dir / "gh.toml"
            p_gh.write_text(
                f'schema_version = 1\n[project]\nid = "pgh"\n[tracker]\nboard_id = "bgh"\ntype = "github"\nrepo = "o/r"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            self.assertEqual(load_profile(p_gh).tracker.done, "closed")

            p_custom = prof_dir / "custom.toml"
            p_custom.write_text(
                f'schema_version = 1\n[project]\nid = "pc"\n[tracker]\nboard_id = "bc"\ntype = "vibe"\nproject = "DEMO"\ndone = "Готово"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            self.assertEqual(load_profile(p_custom).tracker.done, "Готово")

    def test_autonomy_auto_merge_sanitization_and_simplified_models_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "repo"
            prof_dir = Path(tmp) / "profiles"
            repo_dir.mkdir()
            prof_dir.mkdir()
            p_default = prof_dir / "def.toml"
            p_default.write_text(
                f'schema_version = 1\n[project]\nid = "pdef"\n[tracker]\nboard_id = "b1"\ntype = "memory"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            prof = load_profile(p_default)
            self.assertEqual(prof.autonomy.auto_merge, "off")
            self.assertEqual(prof.models.worker, "")
            self.assertEqual(prof.models.reviewer, "")
            self.assertEqual(prof.models.fast, "")

            p_full = prof_dir / "full.toml"
            p_full.write_text(
                f'schema_version = 1\n[project]\nid = "pfull"\n[project.autonomy]\nauto_merge = "all"\n'
                f'require_human_merge_paths = ["migrations/**"]\n'
                f'[tracker]\nboard_id = "b2"\ntype = "memory"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n'
                f'[models]\nworker = "strong-worker"\nfast = "fast-default"\n',
                encoding="utf-8",
            )
            prof_full = load_profile(p_full)
            self.assertEqual(prof_full.autonomy.auto_merge, "all")
            self.assertEqual(prof_full.autonomy.require_human_merge_paths, ("migrations/**",))
            self.assertEqual(prof_full.models.worker, "strong-worker")
            self.assertEqual(prof_full.models.fast, "fast-default")

            p_bad = prof_dir / "bad.toml"
            p_bad.write_text(
                f'schema_version = 1\n[project]\nid = "pbad"\n[project.autonomy]\nauto_merge = "always"\n'
                f'[tracker]\nboard_id = "b3"\ntype = "memory"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(p_bad)

            p_bad_path = prof_dir / "bad_path.toml"
            p_bad_path.write_text(
                f'schema_version = 1\n[project]\nid = "pbad2"\n[project.autonomy]\nrequire_human_merge_paths = ["../escape"]\n'
                f'[tracker]\nboard_id = "b4"\ntype = "memory"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(p_bad_path)

            p_dup = prof_dir / "dup_done.toml"
            p_dup.write_text(
                f'schema_version = 1\n[project]\nid = "pd"\n[tracker]\nboard_id = "bd"\ntype = "memory"\nrework = "REWORK"\ndone = "REWORK"\n'
                f'[repos.app]\npath = "{repo_dir}"\nedit_paths = ["src/**"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_profile(p_dup)

    def test_local_multi_board_profiles_project_context_and_minimal_board_sink(self):
        from autofixer.cli import _apply_outcome_to_board
        from autofixer.core.models import Task
        from autofixer.observability.store import StateStore
        from autofixer.trackers.base import InMemoryTracker, LocalTracker
        from autofixer.workflows.engine import WorkflowOutcome
        from autofixer.workflows.stages import load_project_context_snippets

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            prof_dir = root / "profiles"
            ws_dir = root / "ws"
            (ws_dir / "app").mkdir(parents=True)
            repo_dir.mkdir()
            prof_dir.mkdir()

            # 1) Omitted [tracker] defaults to local board-less tracker
            p_local = prof_dir / "gerda.toml"
            p_local.write_text(
                f'schema_version = 1\n[project]\nid = "gerda"\n'
                f'[repos.app]\npath = "{repo_dir}"\n',
                encoding="utf-8",
            )
            prof_local = load_profile(p_local)
            self.assertEqual(prof_local.tracker.type, "local")
            self.assertEqual(prof_local.tracker.board_id, "local-gerda")
            self.assertEqual(len(prof_local.all_trackers), 1)

            store = StateStore(root / "state.db")
            try:
                lt = LocalTracker(prof_local.tracker, store, project_id="gerda")
                created = lt.create_task(title="Fix login", description="Crash on empty password")
                self.assertEqual(created.key, "LOCAL-1")
                self.assertEqual([t.key for t in lt.list_pending()], ["LOCAL-1"])
                lt.transition(created, "DONE", idempotency_key="loc-done-1")
                self.assertEqual(lt.list_pending(), [])

                # 2) Multi-board [[trackers]] + create_team + instructions/skills injection
                instr = prof_dir / "ok-rules.md"
                instr.write_text("Always preserve PHP 7.4 short_open_tag compatibility.", encoding="utf-8")
                skill_dir = prof_dir / "ok-skill"
                skill_dir.mkdir()
                (skill_dir / "SKILL.md").write_text("Check ok_node logs before editing.", encoding="utf-8")
                (ws_dir / "app" / "AGENTS.md").write_text("Run repo unit tests cleanly.", encoding="utf-8")
                p_multi = prof_dir / "multi.toml"
                p_multi.write_text(
                    'schema_version = 1\n[project]\nid = "ok-proj"\n'
                    'instructions = ["ok-rules.md"]\nskills = ["ok-skill"]\n'
                    '[[trackers]]\nboard_id = "b-vibe"\ntype = "vibe"\nproject = "THP"\ncreate_team = "Автофиксер"\nassignee = "me"\n'
                    '[[trackers]]\nboard_id = "b-gh"\ntype = "github"\nrepo = "org/ok"\nassignee = "me"\n'
                    f'[repos.app]\npath = "{repo_dir}"\n',
                    encoding="utf-8",
                )
                prof_multi = load_profile(p_multi)
                self.assertEqual([t.board_id for t in prof_multi.all_trackers], ["b-vibe", "b-gh"])
                self.assertEqual(prof_multi.tracker.create_team, "Автофиксер")
                ctx = load_project_context_snippets(prof_multi, ws_dir)
                self.assertIn("PHP 7.4 short_open_tag", ctx)
                self.assertIn("Check ok_node logs", ctx)
                self.assertIn("Run repo unit tests", ctx)

                # 3) Minimal external sink: zero comments/moves on deferred/failed; PR link on published; DONE on merged
                mem = InMemoryTracker(prof_multi.tracker)
                t_ext = Task(board_id="b-vibe", key="THP-90", version=1, title="Raw", description="Orig", status="TO DO")
                mem.seed(t_ext)
                _apply_outcome_to_board(
                    mem, prof_multi, t_ext,
                    WorkflowOutcome(run_id="r1", status="deferred", summary="Feature", final_task=t_ext),
                    store=store,
                )
                self.assertEqual(mem.get_task("THP-90").status, "TO DO")
                self.assertEqual(mem.get_task("THP-90").comments, ())
                self.assertEqual(store.get_internal_task("b-vibe", "THP-90")["stage"], "deferred")

                _apply_outcome_to_board(
                    mem, prof_multi, t_ext,
                    WorkflowOutcome(run_id="r2b", status="budget_exhausted", summary="Daily limit", final_task=t_ext),
                    store=store,
                )
                self.assertEqual(mem.get_task("THP-90").status, "TO DO")
                self.assertEqual(mem.get_task("THP-90").comments, ())
                self.assertEqual(store.get_internal_task("b-vibe", "THP-90")["stage"], "ready")

                _apply_outcome_to_board(
                    mem, prof_multi, t_ext,
                    WorkflowOutcome(run_id="r2", status="failed", summary="Boom", final_task=t_ext),
                    store=store,
                )
                self.assertEqual(mem.get_task("THP-90").status, "TO DO")
                self.assertEqual(mem.get_task("THP-90").comments, ())
                self.assertEqual(store.get_internal_task("b-vibe", "THP-90")["stage"], "needs_attention")

                _apply_outcome_to_board(
                    mem, prof_multi, t_ext,
                    WorkflowOutcome(
                        run_id="r3", status="published", summary="Fixed",
                        pr_urls={"app": "https://git.example/org/ok/pull/42"}, final_task=t_ext,
                    ),
                    store=store,
                )
                self.assertEqual(mem.get_task("THP-90").status, "TO DO")
                self.assertEqual(mem.get_task("THP-90").comments, ("PR:\n- app: https://git.example/org/ok/pull/42",))
                self.assertEqual(store.get_internal_task("b-vibe", "THP-90")["stage"], "ready_to_merge")

                _apply_outcome_to_board(
                    mem, prof_multi, t_ext,
                    WorkflowOutcome(run_id="r4", status="merged", summary="Merged", final_task=t_ext),
                    store=store,
                )
                self.assertEqual(mem.get_task("THP-90").status, "DONE")
                self.assertEqual(store.get_internal_task("b-vibe", "THP-90")["stage"], "done")
            finally:
                store.close()

    def test_autonomy_safe_mode_forbidden_topics_and_hooks_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "repo"
            repo_dir.mkdir()
            valid = root / "valid.toml"
            valid.write_text(
                'schema_version = 1\n'
                '[project]\nid = "safe-app"\n'
                '[project.autonomy]\n'
                'auto_merge = "safe"\n'
                'forbidden_topics = ["Billing", "payment", "billing"]\n'
                'require_human_merge_paths = ["**/tariffs/**", "**/auth/**"]\n'
                'stage_verify_cmd = "/opt/checks/stage.sh"\n'
                'stage_verify_timeout_s = 180\n'
                'post_merge_check_cmd = "/opt/checks/prod.sh"\n'
                'post_merge_check_delays_min = [60, 15, 15]\n'
                'auto_revert_on_post_merge_failure = true\n'
                'quiet_auto_merge_notifications = true\n'
                '[tracker]\nboard_id = "b1"\ntype = "local"\n'
                f'[repos.app]\npath = "{repo_dir}"\n',
                encoding="utf-8",
            )
            prof = load_profile(valid)
            self.assertEqual(prof.autonomy.auto_merge, "safe")
            self.assertEqual(prof.autonomy.forbidden_topics, ("billing", "payment"))
            self.assertEqual(prof.autonomy.require_human_merge_paths, ("**/tariffs/**", "**/auth/**"))
            self.assertEqual(prof.autonomy.stage_verify_cmd, "/opt/checks/stage.sh")
            self.assertEqual(prof.autonomy.stage_verify_timeout_s, 180)
            self.assertEqual(prof.autonomy.post_merge_check_cmd, "/opt/checks/prod.sh")
            self.assertEqual(prof.autonomy.post_merge_check_delays_min, (15, 60))
            self.assertTrue(prof.autonomy.auto_revert_on_post_merge_failure)
            self.assertTrue(prof.autonomy.quiet_auto_merge_notifications)

            for bad_name, snippet in [
                ("bad_mode.toml", 'auto_merge = "always"\n'),
                ("bad_timeout.toml", 'stage_verify_timeout_s = 0\n'),
                ("huge_timeout.toml", 'stage_verify_timeout_s = 9999\n'),
                ("bad_delay.toml", 'post_merge_check_delays_min = [-5]\n'),
                ("empty_delay.toml", 'post_merge_check_delays_min = []\n'),
            ]:
                bad = root / bad_name
                bad.write_text(
                    'schema_version = 1\n[project]\nid = "bad-app"\n[project.autonomy]\n'
                    + snippet
                    + f'[repos.app]\npath = "{repo_dir}"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError, msg=bad_name):
                    load_profile(bad)


if __name__ == "__main__":
    unittest.main()
