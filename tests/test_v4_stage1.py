"""Stage 1 contracts across the public CLI, Git worktrees and SQLite ledger."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import verify_workflow_gate
import workflow_mount
import workflow_runner as runner
from na_core import config, git_cas, ledger, orchestrator, verdict_stream, version


BUILD = "echo built > result && git add result && git commit -qm build"


class TestStageOne(unittest.TestCase):
    def test_runner_exports_core_implementations(self):
        for module, names in (
            (ledger, ("RepoLock", "StateStore", "_strict_json_loads", "_clamp_sqlite_int")),
            (verdict_stream, ("_StreamJsonScanner", "_parse_json_object", "_scan_plain_text_line",
                              "_evaluate_review_verdict", "_run_cmd_with_timeout", "_ActiveProcRegistry")),
            (git_cas, ("_git", "_create_worktree", "_atomic_update_refs", "_transition_target_ref_safe",
                       "_promote_target_safe", "_rollback_target_safe")),
            (orchestrator, ("_stage_design", "_stage_build_and_merge", "_stage_review",
                            "_stage_promote_and_deploy", "build_codex_exec_cmd")),
        ):
            for name in names:
                with self.subTest(name=name):
                    self.assertIs(getattr(runner, name), getattr(module, name))
        self.assertIs(runner.run_workflow.__wrapped__, orchestrator.run_workflow)

    def test_version_parity(self):
        self.assertEqual(version.VERSION, "5.1.1-rc.2")
        self.assertEqual(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"], version.VERSION)
        self.assertEqual(version.SCHEMA_VERSION, "5.0")
        for doc in ("README.md", "README.zh-CN.md", "references/stage-contracts.md", "CHANGELOG.md"):
            headings = [line for line in (ROOT / doc).read_text().splitlines() if line.startswith("#")]
            self.assertIn(version.VERSION, headings[0 if doc.startswith("README") else 1])
        self.assertEqual(json.loads((ROOT / "manifest.json").read_text())["version"], version.VERSION)
        self.assertIn(f"# Neon + Astra Dev Team (v{version.VERSION})", (ROOT / "SKILL.md").read_text().splitlines())
        for module in (runner, verify_workflow_gate, workflow_mount):
            self.assertEqual(module.VERSION, version.VERSION)
            value = subprocess.check_output([sys.executable, module.__file__, "--version"], text=True)
            self.assertEqual(value.strip(), version.VERSION)

    def test_design_and_baseline_split_checkpoints(self):
        require_local_git_config()
        for mode, stage in (("standard", "DESIGN"), ("optimization_loop", "BASELINE")):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "repo"
                runner._init_temp_git_repo(repo)
                cmd = "printf baseline"
                if stage == "DESIGN":
                    cmd = "echo locked > DESIGN.md && git add DESIGN.md && git commit -qm design && " + cmd
                rc, state = runner.run_workflow(repo, mode=mode, design_cmd=cmd,
                                                dev_cmd=BUILD, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
                self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
                self.assertEqual(state["schema_version"], version.SCHEMA_VERSION)
                expected = (runner._git_ref_sha(repo, "HEAD^2^"), hashlib.sha256(b"baseline").hexdigest())
                with ledger.StateStore(repo / ".neon-astra/state.db", read_only=True) as store:
                    row = store.conn.execute(
                        "SELECT commit_sha, stdout_sha256, output_sha FROM step_checkpoints WHERE stage=?", (stage,)
                    ).fetchone()
                    self.assertEqual(tuple(row[:2]), expected)
                    self.assertNotIn(":", row["output_sha"])
                    self.assertEqual(store.load_run()["completed_stages"], state["completed_stages"])

    def test_legacy_read_only_migration_and_resume(self):
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            runner._init_temp_git_repo(repo)
            db = repo / ".neon-astra/state.db"
            rc, state = runner.run_workflow(repo, design_cmd="printf audit", dev_cmd=BUILD,
                                            test_cmd="git diff --exit-code", review_cmd="echo BLOCKED")
            self.assertEqual(rc, runner.EXIT_FAILED)
            commit = state["pre_merge_sha"]
            digest = hashlib.sha256(b"audit").hexdigest()
            legacy = f"{commit}:{digest}"
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("UPDATE runs SET schema_version='3.17'")
                conn.execute("UPDATE step_checkpoints SET output_sha=? WHERE stage='DESIGN'", (legacy,))
                conn.execute("UPDATE step_checkpoints SET input_sha=? WHERE stage LIKE 'BUILD:%'", (legacy,))
                conn.execute("ALTER TABLE step_checkpoints DROP COLUMN commit_sha")
                conn.execute("ALTER TABLE step_checkpoints DROP COLUMN stdout_sha256")
                conn.execute("ALTER TABLE step_checkpoints RENAME TO completed_stages")

            before = db.read_bytes()
            with ledger.StateStore(db, read_only=True) as store:
                design = store.inspect_run()["run"]["completed_stages"]["DESIGN"]
                self.assertEqual((design["commit_sha"], design["stdout_sha256"]), (commit, digest))
            self.assertEqual(db.read_bytes(), before)

            for _ in range(2):
                with ledger.StateStore(db) as store:
                    columns = {r[1] for r in store.conn.execute("PRAGMA table_info(step_checkpoints)")}
                    self.assertTrue({"commit_sha", "stdout_sha256"} <= columns)
                    self.assertEqual(store.load_run()["completed_stages"]["DESIGN"], design)
            rc, resumed = runner.run_workflow(repo, resume_run_id=state["run_id"], dev_cmd=BUILD,
                                             test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc, runner.EXIT_OK, resumed.get("error"))
            self.assertEqual(resumed["completed_stages"]["BUILD:default"]["ts"],
                             state["completed_stages"]["BUILD:default"]["ts"])

    def test_config_layers_and_explicit_cli_overrides(self):
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            runner._init_temp_git_repo(repo)
            path = Path(tmp) / "workflow.toml"
            path.write_text(f"""
[defaults]
max_tokens = 100
modules = ["default"]
dev_cmd = "{BUILD}"
[presets.ci]
max_tokens = 200
modules = ["preset"]
allow_noop_stages = true
[overlay]
max_tokens = 300
review_cmd = "echo BLOCKED"
""")
            options = config.load_config(path, "ci")
            self.assertEqual(options["max_tokens"], 300)
            self.assertEqual(options["modules"], ["preset"])
            self.assertNotIn("dev_cmd", config.load_config(path, "ci", {"codex_dev_prompt": "build"}))
            result = subprocess.run(
                [sys.executable, runner.__file__, "--repo", str(repo), "--config", str(path),
                 "--preset", "ci", "--module", "cli", "--max-tokens", "400",
                 "--no-allow-noop-stages", "--test-cmd", "git diff --exit-code", "--review-cmd", PASS_REVIEW],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            state = json.loads(result.stdout)
            self.assertEqual(state["status"], "DONE")
            self.assertEqual(state["modules"], ["cli"])
            self.assertEqual(state["limits"]["max_tokens"], 400)

    def test_bad_config_fails_before_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.toml"
            path.write_text("max_tokens = true")
            with self.assertRaisesRegex(ValueError, "max_tokens"):
                config.load_config(path)
            with self.assertRaisesRegex(ValueError, "unknown workflow preset"):
                config.load_config(path, "missing")
            with self.assertRaisesRegex(ValueError, "--config"):
                config.load_config(preset="ci")
