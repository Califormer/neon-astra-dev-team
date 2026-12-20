"""End-to-end reporting, human handoff and iteration budgets on a real WAL ledger."""

from concurrent.futures import ThreadPoolExecutor
import time
import hashlib
import html
import json
import os
import secrets
import select
import sqlite3
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow_runner as runner


BUILD = 'echo built > "$NA_MODULE" && git add "$NA_MODULE" && git commit -qm build'


class TestStageThree(unittest.TestCase):
    def setUp(self):
        require_local_git_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.db = self.repo / ".neon-astra/state.db"
        self.report_cmd = [sys.executable, str(SCRIPTS / "workflow_report.py")]

    def workflow(self, *args, test="true", review=PASS_REVIEW, expected=runner.EXIT_OK):
        proc = subprocess.run(
            [sys.executable, runner.__file__, "--repo", self.repo, "--dev-cmd", BUILD,
             "--test-cmd", test, "--review-cmd", review, *args],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        return json.loads(proc.stdout)

    def report(self, action, *args, expected=0):
        proc = subprocess.run(
            [*self.report_cmd, action, "--state-db", self.db, *args],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        return proc.stdout if not expected else proc.stderr

    def snapshot(self, rid):
        return json.loads(self.report("status", "--run-id", rid, "--json"))

    def test_status_text_json_and_bounded_watch(self):
        state = self.workflow(test="printf failed && exit 7", expected=runner.EXIT_FAILED)
        rid = state["run_id"]
        self.report("pause", "--run-id", rid)
        before = self.db.read_bytes()
        text = self.report("status")
        for field in (rid, "PAUSED", "main", self.base, state["candidate_sha"], "exit_code=7",
                      "duration_ms", "stdout_sha256", "tokens", "cost_usd", "HUMAN_PAUSE"):
            self.assertIn(field, text)
        watched = self.report("status", "--json", "--watch", "--max-polls", "1", "--interval", "60")
        data = self.snapshot(rid)
        self.assertEqual(json.loads(watched), data)
        self.assertEqual(data["usage"], state["usage"])
        self.assertEqual(data["audit_log"][-1]["event"], "HUMAN_PAUSE")
        check = next(row for row in data["checkpoints"] if row["stage"] == "TEST")
        self.assertEqual(check["exit_code"], 7)
        self.assertEqual(check["commit_sha"], state["candidate_sha"])
        self.assertEqual(check["stdout_sha256"], hashlib.sha256(b"failed").hexdigest())
        self.assertEqual(self.db.read_bytes(), before)
        self.assertIn("not found", self.report("status", "--run-id", "missing", expected=1))

    def test_audit_verification_for_all_readers(self):
        key = self.root / "key"
        key.write_bytes(secrets.token_bytes(32))
        key.chmod(0o600)
        anchor = self.root / "anchor"
        out = self.root / "report.html"
        flags = ["--audit-hmac-key-file", key, "--audit-anchor-file", anchor]
        self.workflow(*flags)
        readers = (
            [*self.report_cmd, "status", "--state-db", self.db, "--json"],
            [*self.report_cmd, "html", "--state-db", self.db, "--out", out],
            [sys.executable, runner.__file__, "--db", self.db, "--inspect"],
        )

        def check(args, expected):
            for cmd in readers:
                with self.subTest(command=cmd[1:3], expected=expected):
                    result = subprocess.run([*cmd, *args], capture_output=True, text=True, timeout=10)
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("audit verification failed", result.stdout + result.stderr)
                        self.assertFalse(out.exists())
                    elif "html" in cmd:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(f"audit_status: {expected}", result.stdout)
                        self.assertIn(f"audit_status: {expected}", out.read_text())
                        out.unlink()
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)["audit_status"], expected)

        self.assertIn("audit_status: not_verified", self.report("status"))
        check([], "not_verified")
        check(flags, "verified")
        for protected in (key, anchor):
            self.assertIn("refusing to overwrite", self.report("html", *flags, "--out", protected, expected=1))
        with patch.dict(os.environ, NA_AUDIT_HMAC_KEY_FILE=str(key)):
            check([], "verified")
        original = anchor.read_bytes()
        anchor.write_text("{}")
        check(flags, None)
        anchor.write_bytes(original)
        with sqlite3.connect(self.db) as conn:
            conn.execute("UPDATE audit_events SET event='ALTERED' WHERE id=(SELECT MIN(id) FROM audit_events)")
        conn.close()
        check(flags, None)
        check([], "not_verified")

    def test_watch_refreshes_open_wal_and_stops_at_done(self):
        state = self.workflow(test="exit 1", expected=runner.EXIT_FAILED)
        rid = state["run_id"]
        cmd = [*self.report_cmd, "status", "--state-db", self.db, "--json", "--watch", "--interval", "0.1"]
        with runner.StateStore(self.db) as writer:
            writer.handoff(rid, "pause")
            with subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as watcher:
                try:
                    self.assertTrue(select.select([watcher.stdout], [], [], 10)[0])
                    self.assertEqual(json.loads(watcher.stdout.readline())["status"], "PAUSED")
                    writer.handoff(rid, "resume")
                    self.workflow("--resume", rid)
                    output, errors = watcher.communicate(timeout=10)
                finally:
                    if watcher.poll() is None:
                        watcher.kill()
                self.assertEqual(watcher.returncode, 0, errors)
                self.assertEqual(json.loads(output.splitlines()[-1])["status"], "DONE")

    def test_html_escapes_error_and_audit_and_refuses_symlinks(self):
        error = """<script>alert("bad")</script> & 'error'"""
        reason = "<img src=x onerror='bad()'> & retry"
        state = self.workflow(test=f"echo {shlex.quote(error)} && exit 9", expected=runner.EXIT_FAILED)
        self.report("pause", "--run-id", state["run_id"], "--reason", reason)
        out = self.root / "offline/run.html"
        self.report("html", "--run-id", state["run_id"], "--out", out)
        page = out.read_text()
        for item in ("color-scheme:dark", "<style>", "<table>", "Stage checkpoints", "Audit trail",
                     state["candidate_sha"], "HUMAN_PAUSE", html.escape(error), html.escape(reason)):
            self.assertIn(item, page)
        self.assertNotRegex(page.lower(), r"https?://|<script|<img|<link|@import|url\(")
        link = self.root / "link.html"
        link.symlink_to(out)
        self.assertIn("symlink", self.report("html", "--out", link, expected=1))
        self.assertEqual(out.read_text(), page)
        self.assertIn("ledger", self.report("html", "--out", self.db, expected=1))

    def test_handoff_blocks_resume_until_human_release(self):
        state = self.workflow(test="exit 3", expected=runner.EXIT_FAILED)
        rid = state["run_id"]
        self.assertIn("FAILED", self.report("resume", "--run-id", rid, expected=1))
        for action, status, extra in (("pause", "PAUSED", []), ("take-over", "HUMAN_TAKEOVER", ["--owner", "Ada"])):
            self.report(action, "--run-id", rid, "--reason", "inspect", *extra)
            snapshot = self.snapshot(rid)
            blocked = self.workflow("--resume", rid, expected=runner.EXIT_FAILED)
            self.assertIn(status, blocked["error"])
            self.assertEqual(snapshot["status"], status)
            self.assertEqual(self.snapshot(rid), snapshot)
            self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)
        self.report("resume", "--run-id", rid, "--reason", "verified")
        resumed = self.snapshot(rid)
        self.assertEqual(resumed["status"], "RESUMABLE")
        events = resumed["audit_log"][-3:]
        self.assertEqual([e["event"] for e in events], ["HUMAN_PAUSE", "HUMAN_TAKEOVER", "HUMAN_RESUME"])
        self.assertEqual(events[1]["detail"]["owner"], "Ada")
        self.assertEqual(events[1]["detail"]["reason"], "inspect")
        done = self.workflow("--resume", rid)
        self.assertEqual(done["status"], "DONE")
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), done["final_sha"])
        self.assertEqual(self.snapshot(rid)["promoted_sha"], done["promoted_sha"])
        self.assertIn("DONE", self.report("pause", "--run-id", rid, expected=1))
        self.assertIn("DONE", self.report("take-over", "--run-id", rid, "--owner", "Ada", expected=1))

    def test_live_pause_between_checks_and_takeover_before_promotion(self):
        def handoff(action):
            cmd = shlex.join([*self.report_cmd, *action, "--state-db", str(self.db)])
            return cmd + ' --run-id "$NA_RUN_ID" >/dev/null'

        test = handoff(["pause"])
        released = self.root / "released"
        review = f"while ! test -f {released}; do sleep 0.05; done; " + PASS_REVIEW
        paused = self.workflow(test=test, review=review, expected=runner.EXIT_FAILED)
        rid = paused["run_id"]
        self.assertIn("PAUSED", paused["error"])
        self.assertNotIn("REVIEW", [e["stage"] for e in self.snapshot(rid)["audit_log"]])
        self.report("resume", "--run-id", rid)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.workflow, "--resume", rid, test=test, review=review, expected=runner.EXIT_FAILED)
            try:
                deadline = time.monotonic() + 15
                while not any(e["stage"] == "REVIEW" and e["event"] == "STEP_START"
                              for e in self.snapshot(rid)["audit_log"]):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.report("take-over", "--run-id", rid, "--owner", "Lin")
            finally:
                released.touch()
            taken = future.result()
        self.assertIn("HUMAN_TAKEOVER", taken["error"])
        self.assertNotIn("PROMOTE_INTENT", [e["event"] for e in self.snapshot(rid)["audit_log"]])
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)
        self.report("resume", "--run-id", rid)
        done = self.workflow("--resume", rid, test=test, review=review)
        self.assertEqual(done["status"], "DONE")

    def test_max_iterations_counts_failed_attempts_and_excludes_cache(self):
        failed = self.workflow("--max-iterations", "3", test="exit 1", expected=runner.EXIT_FAILED)
        rid = failed["run_id"]
        tripped = self.workflow("--resume", rid, expected=runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(tripped["status"], "TRIPPED_MAX_ITERATIONS")
        watched = self.report("status", "--watch", "--json", "--interval", "60", "--max-polls", "2")
        events = json.loads(watched)["audit_log"]
        self.assertEqual(events[-1]["event"], "TRIPPED_MAX_ITERATIONS")
        self.assertEqual([e["stage"] for e in events if e["event"] == "STEP_START"],
                         ["BUILD:default", "INTEGRATE", "TEST"])
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)
        done = self.workflow("--resume", rid, "--max-iterations", "5")
        self.assertEqual(done["status"], "DONE")

    def test_parallel_builds_share_one_limit(self):
        state = self.workflow("--module", "alpha", "--module", "beta", "--max-iterations", "1",
                              expected=runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(state["status"], "TRIPPED_MAX_ITERATIONS")
        events = self.snapshot(state["run_id"])["audit_log"]
        self.assertEqual(sum(e["event"] == "STEP_START" for e in events), 1)
        self.assertEqual(sum(e["event"] == "STEP_END" for e in events), 1)
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)

    def test_exhausted_deploy_budget_stops_before_promotion(self):
        state = self.workflow("--deploy-check-cmd", "true", "--max-iterations", "4",
                              expected=runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(state["status"], "TRIPPED_MAX_ITERATIONS")
        self.assertNotIn("PROMOTE_INTENT", [e["event"] for e in self.snapshot(state["run_id"])["audit_log"]])
        self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)
        done = self.workflow("--resume", state["run_id"], "--max-iterations", "0", "--deploy-check-cmd", "true")
        self.assertEqual(done["status"], "DONE")
