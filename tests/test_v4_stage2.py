"""Runtime verification and evidence across the runner, SQLite ledger and manifest gate."""

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from contextlib import closing
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import workflow_mount
import workflow_runner as runner


BUILD = "echo built > result && git add result && git commit -qm build"
TEST = 'test "$NA_STAGE" = TEST && test "$(git rev-parse HEAD)" = "$NA_CANDIDATE_SHA" && grep -qx built result && printf tested'
QA = 'test "$NA_STAGE" = QA && test "$(git rev-parse HEAD)" = "$NA_CANDIDATE_SHA" && grep -qx built result && printf checked'


class TestStageTwo(unittest.TestCase):
    def setUp(self):
        require_local_git_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.db = self.repo / ".neon-astra/state.db"

    def run_cli(self, *args, review=PASS_REVIEW):
        proc = subprocess.run(
            [sys.executable, runner.__file__, "--repo", str(self.repo), "--dev-cmd", BUILD,
             "--review-cmd", review, *args], capture_output=True, text=True,
        )
        self.assertTrue(proc.stdout, proc.stderr)
        return proc.returncode, json.loads(proc.stdout)

    def assert_unpromoted(self):
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)
        self.assertFalse((self.repo / "result").exists())

    def test_default_requires_test_even_with_qa(self):
        for args in ([], ["--qa-cmd", QA], ["--test-cmd", " "]):
            rc, state = self.run_cli(*args)
            self.assertEqual(rc, runner.EXIT_USAGE, state)
            self.assertIn("test", state["error"].lower())
            self.assert_unpromoted()
        rc, state = runner.run_workflow(self.repo, allow_noop_stages=True)
        self.assertEqual((rc, state["status"]), (runner.EXIT_OK, "DRY_RUN_DONE"))
        self.assert_unpromoted()

    def test_explicit_opt_out_is_visible_in_custom_report(self):
        report = self.root / "reports/summary.md"
        rc, state = self.run_cli("--allow-untested-promote", "--pr-evidence", str(report))
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        self.assertIn("TEST skipped", report.read_text())
        self.assertNotIn("TEST", state["completed_stages"])
        self.assertFalse(list(self.db.parent.glob("pr-evidence-*.md")))

    def test_evidence_cannot_clobber_the_ledger(self):
        rc, state = self.run_cli("--test-cmd", TEST, "--pr-evidence", str(self.db))
        self.assertEqual(rc, runner.EXIT_USAGE, state)
        self.assertIn("already exists", state["error"])
        self.assert_unpromoted()

    def test_failed_checks_block_review_and_can_be_retried(self):
        failure = "printf failed && exit 7"
        rc, state = self.run_cli("--test-cmd", failure, "--qa-cmd", QA)
        rid = state["run_id"]
        for stage in ("TEST", "QA"):
            if stage == "QA":
                rc, state = self.run_cli("--resume", rid, "--test-cmd", TEST, "--qa-cmd", failure)
            self.assertEqual((rc, state["current_stage"]), (runner.EXIT_FAILED, stage))
            self.assertNotIn("REVIEW", state["completed_stages"])
            self.assert_unpromoted()
            with runner.StateStore(self.db, read_only=True) as store:
                row = store.conn.execute(
                    "SELECT exit_code, commit_sha, stdout_sha256 FROM step_checkpoints WHERE run_id=? AND stage=?",
                    (rid, stage),
                ).fetchone()
                self.assertEqual(tuple(row), (7, state["candidate_sha"], hashlib.sha256(b"failed").hexdigest()))
                snap = store.inspect_run(rid)
                self.assertNotIn(stage, snap["run"]["completed_stages"])
                self.assertFalse(any(e["stage"] in ("REVIEW", "RELEASE") for e in snap["audit_events"]))
                if stage == "TEST":
                    self.assertNotIn("QA", snap["run"]["completed_stages"])
        rc, _ = self.run_cli("--resume", rid, "--test-cmd", TEST)
        self.assertEqual(rc, runner.EXIT_USAGE)
        with runner.StateStore(self.db, read_only=True) as store:
            self.assertFalse(any(e["stage"] == "REVIEW" for e in store.list_audit_events(rid)))
        rc, state = self.run_cli("--resume", rid, "--test-cmd", TEST, "--qa-cmd", QA)
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        self.assertIn("REVIEW", state["completed_stages"])

    def test_mutation_blocks_promotion_even_on_zero_exit(self):
        for stage, cmd in (("TEST", "git commit --allow-empty -qm moved"),
                           ("QA", "echo changed >> result"), ("REVIEW", "chmod 600 result && " + PASS_REVIEW)):
            with self.subTest(stage=stage):
                rc, state = runner.run_workflow(
                    self.repo, dev_cmd=BUILD, test_cmd=cmd if stage == "TEST" else TEST,
                    qa_cmd=cmd if stage == "QA" else None, review_cmd=cmd if stage == "REVIEW" else PASS_REVIEW,
                )
                self.assertEqual((rc, state["current_stage"]), (runner.EXIT_FAILED, stage))
                self.assertIn("mutated", state["error"])
                self.assert_unpromoted()

    def test_integrated_checks_wal_evidence_and_purge(self):
        config = self.root / "workflow.toml"
        config.write_text(f"test_cmd = '{TEST}'\nqa_cmd = '{QA}'\n")
        design = "echo locked > DESIGN.md && git add DESIGN.md && git commit -qm design && printf designed"
        rc, state = self.run_cli("--config", str(config), "--design-cmd", design)
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        rid = state["run_id"]
        sha = runner._git_ref_sha(self.repo, "main")
        self.assertEqual(state["candidate_sha"], sha)
        self.assertNotEqual(sha, self.base)
        report = (self.db.parent / f"pr-evidence-{rid}.md").read_text()
        for value in (rid, "main", self.base, sha, "final_sha", "REVIEW verdict: PASS", "DESIGN.md",
                      hashlib.sha256(b"designed").hexdigest()):
            self.assertIn(value, report)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            stages = [r[0] for r in db.execute(
                "SELECT stage FROM audit_events WHERE run_id=? AND event='STEP_END' ORDER BY id", (rid,))]
            self.assertEqual(stages[-3:], ["TEST", "QA", "REVIEW"])
            for stage, out in (("TEST", b"tested"), ("QA", b"checked")):
                row = db.execute(
                    """SELECT exit_code, skipped_noop, commit_sha, stdout_sha256, duration_ms
                       FROM step_checkpoints WHERE run_id=? AND stage=?""", (rid, stage)
                ).fetchone()
                self.assertEqual(row[:4], (0, 0, sha, hashlib.sha256(out).hexdigest()))
                self.assertGreaterEqual(row[4], 0)
                self.assertIn(f"{stage} PASS (exit_code=0", report)
                self.assertIn(row[3], report)
        workflow_mount.unmount_workspace(self.repo, purge_state=True)
        self.assertFalse(self.db.parent.exists())

    def test_gate_requires_matching_passing_ledger_row(self):
        rc, state = self.run_cli("--test-cmd", TEST)
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        rid = state["run_id"]
        manifest = self.root / "release.json"
        data = dict(stage="release", developer_model="dev", round1_acceptor_model="acceptor",
                    round2_reviewer_model="reviewer", round2_reasoning_tier="xhigh",
                    round1_verdict="PASS", round2_verdict="PASS", test_exit_code=0, skipped_tests=0,
                    deploy_check_exit_code=0, unresolved_blockers=0, fix_rounds_used=0,
                    release_tag="v4", release_notes_path="notes.md", candidate_sha=state["candidate_sha"])

        def verify(expected, *args):
            manifest.write_text(json.dumps(data))
            proc = subprocess.run([sys.executable, str(SCRIPTS / "verify_workflow_gate.py"), "--stage",
                                   "release", "--manifest", str(manifest), *args], capture_output=True, text=True)
            self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
            if expected:
                self.assertIn("TEST", proc.stdout)

        flags = ("--state-db", str(self.db), "--run-id", rid)
        verify(0, *flags)
        verify(2, "--state-db", str(self.db), "--run-id", "other")
        data.update(state_db=str(self.db), run_id=rid)
        verify(0)
        data["candidate_sha"] = self.base
        verify(2)
        del data["candidate_sha"]
        verify(0)
        with closing(sqlite3.connect(self.db)) as db:
            for change in ("exit_code=1", "exit_code=0, skipped_noop=1", "skipped_noop=0, commit_sha='wrong'"):
                db.execute(f"UPDATE step_checkpoints SET {change} WHERE stage='TEST'")
                db.commit()
                verify(2)
            db.execute("DELETE FROM step_checkpoints WHERE stage='TEST'")
            db.commit()
            verify(2, *flags)
