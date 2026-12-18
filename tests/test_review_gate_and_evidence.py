import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from test_helpers import setUpModule

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "examples/review_gate.py"
sys.path.insert(0, str(ROOT / "scripts"))
import workflow_runner as runner


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.path = self.root / "receipt.json"

    def candidate(self, name):
        (self.repo / name).write_text("one\ntwo\n")
        runner._git(self.repo, ["add", "."])
        runner._git(self.repo, ["commit", "-qm", "edit"])
        self.sha = runner._git_ref_sha(self.repo, "HEAD")
        self.receipt = dict(candidate_sha=self.sha, base_sha=self.base, run_id="run", passed=True, exit_code=0)
        self.path.write_text(json.dumps(self.receipt))

    def check_gate(self, reason=None, *args):
        env = dict(os.environ, NA_BASE_SHA=self.base, NA_CANDIDATE_SHA=self.sha,
                   NA_RUN_ID="run", NA_VERIFICATION_EVIDENCE_PATH=str(self.path))
        proc = subprocess.run([GATE, *args], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, int(bool(reason)), proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], "BLOCKED" if reason else "PASS")
        self.assertEqual(data["reason_codes"], [reason] if reason else [])

    def test_real_diff_and_overrides(self):
        self.candidate("SECURITY.md")
        self.check_gate("PROTECTED_PATH")
        self.check_gate(None, "--protected-prefix", "other/", "--max-diff-lines", "2")
        self.check_gate("DIFF_TOO_LARGE", "--protected-prefix", "other/", "--max-diff-lines", "1")

    def test_bad_receipts_and_builder_report(self):
        self.candidate("report.json")
        self.check_gate()
        for key, value in [("candidate_sha", self.base), ("base_sha", self.sha), ("run_id", "old")]:
            self.path.write_text(json.dumps(self.receipt | {key: value}))
            self.check_gate("STALE_EVIDENCE")
        for raw in ("{", "[]", json.dumps(self.receipt | {"passed": 1}), json.dumps(self.receipt | {"passed": False})):
            self.path.write_text(raw)
            self.check_gate("INVALID_EVIDENCE")
        self.path.unlink()
        (self.repo / "report.json").write_text(json.dumps(self.receipt))
        self.check_gate("MISSING_EVIDENCE")
        self.path = self.repo / "report.json"
        self.check_gate("IN_TREE_EVIDENCE")

    def test_runner_receipts(self):
        commands = {"TEST": "grep ok shared.txt", "LINT": "git diff --check", "QA": "test -s shared.txt"}
        rc, state = runner.run_workflow(
            self.repo, dev_cmd="echo ok >> shared.txt && git commit -qam build",
            test_cmd=commands["TEST"], lint_cmd=commands["LINT"], qa_cmd=commands["QA"],
            review_cmd=f'cp "$NA_VERIFICATION_EVIDENCE_PATH" {shlex.quote(str(self.path))} && python3 -I {shlex.quote(str(GATE))}')
        self.assertEqual(rc, 0, state.get("error"))
        for stage, cmd in commands.items():
            path = self.repo / ".neon-astra" / f"verification-{state['run_id']}-{stage}.json"
            receipt = json.loads(path.read_text())
            self.assertTrue(receipt.pop("timestamp"))
            self.assertEqual(receipt, dict(stage=stage, base_sha=self.base, candidate_sha=state["promoted_sha"],
                                           run_id=state["run_id"], passed=True, exit_code=0,
                                           test_cmd_fingerprint=hashlib.sha256(cmd.encode()).hexdigest()))
            if stage == "TEST":
                self.assertEqual(path.read_bytes(), self.path.read_bytes())

    def test_failed_verification(self):
        rc, state = runner.run_workflow(self.repo, dev_cmd="echo ok >> shared.txt && git commit -qam build",
                                        test_cmd="exit 7", review_cmd="echo PASS")
        self.assertEqual(rc, runner.EXIT_FAILED)
        path = self.repo / ".neon-astra" / f"verification-{state['run_id']}-TEST.json"
        receipt = json.loads(path.read_text())
        self.assertIs(receipt["passed"], False)
        self.assertEqual(receipt["exit_code"], 7)
        self.assertNotIn("REVIEW", state["completed_stages"])

    def test_demo(self):
        proc = subprocess.run([ROOT / "examples/quickstart_demo.sh"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("Unchanged main"), 3)
        self.assertIn("Promoted main", proc.stdout)
