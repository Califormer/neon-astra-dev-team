"""Filesystem and audit boundaries for real REVIEW subprocesses."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_helpers import PASS_REVIEW, setUpModule

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import workflow_runner as runner
from na_core import review_isolation as isolation, sandbox, stage_attempt

BUILD = "echo built >> shared.txt && git commit -qam build"


class ReviewIsolation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.db = self.repo / ".neon-astra/state.db"

    def workflow(self, command, **opts):
        return runner.run_workflow(self.repo, dev_cmd=BUILD, test_cmd="true", review_cmd=command, **opts)

    def detail(self, state, event):
        with runner.StateStore(self.db, read_only=True) as store:
            self.assertTrue(store.verify_audit_chain(state["run_id"]))
            return store.last_audit_detail(state["run_id"], "REVIEW", event)

    def test_required_local_fails_before_execution_and_is_pinned(self):
        args = [sys.executable, "-B", runner.__file__, "--repo", self.repo, "--dev-cmd", BUILD,
                "--test-cmd", "true", "--review-cmd", "chmod 600 shared.txt && " + PASS_REVIEW,
                "--sandbox-backend", "local"]
        proc = subprocess.run([*args, "--require-review-isolation"], text=True, capture_output=True)
        self.assertEqual(proc.returncode, runner.EXIT_FAILED, proc.stderr)
        state = json.loads(proc.stdout)
        self.assertIn("--require-review-isolation", state["error"])
        self.assertTrue(state["policy"]["require_review_isolation"])
        self.assertNotIn("REVIEW", state["completed_stages"])
        self.assertEqual(self.detail(state, "REVIEW_ISOLATION_REQUIRED")["runner_isolation"],
                         "landlock_partial" if isolation.landlock_available() else "none")
        proc = subprocess.run([*args, "--resume", state["run_id"], "--no-require-review-isolation"],
                              text=True, capture_output=True)
        self.assertEqual(proc.returncode, runner.EXIT_USAGE)
        self.assertIn("mismatch", json.loads(proc.stdout)["error"])

    def test_landlock_never_counts_as_full(self):
        with patch.object(isolation, "landlock_available", return_value=True), \
                patch("na_core.doctor.probe_sandbox", return_value={"status": "WARN"}):
            rc, state = self.workflow(PASS_REVIEW, require_review_isolation=True)
        self.assertEqual(rc, runner.EXIT_FAILED)
        self.assertEqual(self.detail(state, "REVIEW_ISOLATION_REQUIRED")["runner_isolation"], "landlock_partial")

    def test_full_isolation_routes_only_to_snapshot_backends(self):
        for backend, level in ((sandbox.BubblewrapBackend(), "bwrap"), (sandbox.DockerBackend("local"), "docker")):
            ctx = SimpleNamespace(backend=backend, state={"policy": {"require_review_isolation": True}})
            attempt = stage_attempt._StageAttempt(ctx, "REVIEW", self.repo, self.base, "fp", False, True,
                                                  False, None, None)
            process, kind = attempt._runner(None, PASS_REVIEW, None)
            self.assertIs(process.backend, backend)
            self.assertEqual(kind, "verification_cmd")
            self.assertEqual(attempt.review_detail["runner_isolation"], level)
            self.assertFalse(attempt.review_detail["codex_sandbox_bypass"])
            # Direct inference bypasses the verification snapshot, even with a pinned backend.
            self.assertEqual(attempt._runner(object(), ["codex", "exec"], None), (None, None))

    def test_absolute_metadata_changes(self):
        for operation in ("p.chmod(0o600)", "os.utime(p, (1, 1))"):
            with self.subTest(operation=operation):
                script = "import os, pathlib; p=pathlib.Path('shared.txt').resolve(); " + operation
                rc, state = self.workflow(f'python3 -c "{script}" && ' + PASS_REVIEW)
                self.assertEqual(rc, runner.EXIT_FAILED)
                self.assertIn("mutated", state["error"])
                self.assertIsNotNone(self.detail(state, "REVIEW_MUTATED_CANDIDATE"))
                self.assertEqual(runner._git_ref_sha(self.repo, "main"), self.base)

    def test_metadata_paths_and_replacements(self):
        capture, verify = isolation.capture_worktree_metadata, isolation.verify_worktree_metadata
        for name in ("shared.txt", ".git/HEAD", ".git/refs/heads/main"):
            path = self.repo / name
            before = capture(self.repo)
            replacement = self.root / "replacement"
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
            self.assertFalse(verify(self.repo, before))
        before = capture(self.repo)
        (self.repo / "extra").touch()
        self.assertFalse(verify(self.repo, before))
        before = capture(self.repo)
        (self.repo / "extra").unlink()
        self.assertFalse(verify(self.repo, before))

    @unittest.skipUnless(isolation.landlock_available(), "Landlock ABI 3+ required")
    def test_landlock_denies_content_writes_allows_scratch(self):
        cmd = '''touch "$TMPDIR/test" "$CODEX_HOME/test" && echo scratch >/dev/null &&
            ! (echo bad > "$PWD/shared.txt") && grep -q built shared.txt && ''' + PASS_REVIEW
        rc, state = self.workflow(cmd)
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        self.assertEqual(self.detail(state, "STEP_END")["runner_isolation"], "landlock_partial")

    def test_bypass_and_boundary_are_independent(self):
        for bypass_cmd in (
            ["codex", "--dangerously-bypass-approvals-and-sandbox"],
            ["codex", "exec", "--yolo"],
            "codex exec -s danger-full-access",
            "codex exec --sandbox danger-full-access",
            "codex exec --sandbox=danger-full-access",
            "codex exec -sdanger-full-access",
            "codex exec -c sandbox_mode=danger-full-access",
            'codex exec -c \'sandbox_mode="danger-full-access"\'',
            "codex exec --config=sandbox_mode=danger-full-access",
        ):
            with self.subTest(bypass_cmd=bypass_cmd):
                self.assertTrue(isolation.detect_codex_sandbox_bypass(bypass_cmd))
        for safe_cmd in (
            "codex exec --sandbox read-only",
            "codex exec -s workspace-write",
            "codex exec -c sandbox_mode=read-only",
            ["codex", "exec", "--config", "model=gpt-6.3-astra"],
        ):
            with self.subTest(safe_cmd=safe_cmd):
                self.assertFalse(isolation.detect_codex_sandbox_bypass(safe_cmd))
        with patch.object(isolation, "landlock_available", return_value=False):
            rc, state = self.workflow(": --sandbox=danger-full-access && " + PASS_REVIEW)
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        with runner.StateStore(self.db, read_only=True) as store:
            loaded = store.load_run(state["run_id"])
        for data in (self.detail(state, "STEP_END"), state["completed_stages"]["REVIEW"],
                     loaded["completed_stages"]["REVIEW"]):
            self.assertEqual(data["runner_isolation"], "none")
            self.assertIs(data["codex_sandbox_bypass"], True)
        verdict_file = self.repo / ".neon-astra" / f"review-verdict-{state['run_id']}.json"
        self.assertTrue(verdict_file.exists())
        saved = json.loads(verdict_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["verdict_payload"]["verdict"], "PASS")
        self.assertEqual(self.detail(state, "STEP_END")["review_verdict_file"], verdict_file.name)

    def test_blocked_review_persists_findings_payload(self):
        blocked_json = json.dumps({
            "verdict": "BLOCKED",
            "reason_codes": ["BUG_LOGIC"],
            "findings": [{"severity": "high", "file": "shared.txt", "detail": "seeded defect"}],
            "summary": "Found seeded defect",
        })
        cmd = f"printf '%s\\n' '{blocked_json}'"
        rc, state = self.workflow(cmd)
        self.assertEqual(rc, runner.EXIT_FAILED)
        verdict_file = self.repo / ".neon-astra" / f"review-verdict-{state['run_id']}.json"
        self.assertTrue(verdict_file.exists())
        saved = json.loads(verdict_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["verdict_payload"]["verdict"], "BLOCKED")
        self.assertEqual(saved["verdict_payload"]["findings"][0]["detail"], "seeded defect")
        self.assertEqual(self.detail(state, "REVIEW_REJECTED")["review_verdict_file"], verdict_file.name)

    def test_codex_transient_reconnecting_error_does_not_poison_pass(self):
        from na_core.adapters.codex import CodexAdapter
        adapter = CodexAdapter()
        reconn = adapter.decode_event({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"})
        self.assertIsNone(reconn.error)
        fallback = adapter.decode_event({"type": "error", "message": "Falling back from WebSockets to HTTPS transport. stream disconnected"})
        self.assertIsNone(fallback.error)
        mkt = adapter.decode_event({"id": "item_0", "type": "error", "message": "Codex could not update marketplace `context-mode`: timed out"})
        self.assertIsNone(mkt.error)
        fatal = adapter.decode_event({"type": "error", "message": "Fatal authentication failure"})
        self.assertEqual(fatal.error, "Codex stream error event error")
        turn_fail = adapter.decode_event({"type": "turn.failed", "error": {"message": "failed"}})
        self.assertEqual(turn_fail.error, "Codex stream error event turn.failed")
