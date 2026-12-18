"""Hermetic process policy, receipt, and transport regressions."""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_helpers import setUpModule
from test_v44_hardening import _init_repo
from test_v45_control_plane_and_trust import OPTIONS
import workflow_runner as runner
from na_core import guards, sandbox, transport_guard as guard
from na_core.process_runner import ProcessRunner


class HarnessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = _init_repo(self.root / "repo")

    def test_verification_mounts_and_network(self):
        for backend, flag in ((sandbox.BubblewrapBackend(), "--unshare-net"),
                              (sandbox.DockerBackend("offline"), "--network=none")):
            with ExitStack() as resources, patch.object(sandbox, "_tool", side_effect=lambda x: x), \
                    patch.object(sandbox, "_remove_container"):
                cmd, env, _ = backend.prepare(["true"], {"SECRET": "unused"}, self.repo,
                                              sandbox.ExecutionPolicy("verification_cmd"), resources)
                self.assertIn(flag, cmd)
                self.assertNotIn("SECRET", env)
                self.assertNotIn(str(self.repo), " ".join(cmd))
                self.assertNotIn("/var/run", " ".join(cmd))
                with self.assertRaises(OSError):
                    backend.prepare(["true"], {}, self.repo, sandbox.ExecutionPolicy("agent_inference"), resources)

    def test_local_does_not_advertise_offline_or_change_codex_flags(self):
        runner = ProcessRunner()
        with patch("subprocess.Popen") as spawn:
            self.assertEqual(runner.run("true", self.repo, 1, kind="verification_cmd")[0], 126)
            spawn.assert_not_called()
        argv = ["echo", "-s", "read-only"]
        self.assertEqual(runner.run(argv, self.repo, 1, kind="agent_inference")[1].strip(), "-s read-only")

    def test_os_user_drops_groups_and_refuses_root(self):
        with self.assertRaises(PermissionError):
            sandbox.OsUserBackend("root")
        with patch("os.geteuid", return_value=0), ExitStack() as resources:
            backend = sandbox.OsUserBackend("nobody")
            _, env, opts = backend.prepare(["codex"], {"SECRET": "unused"}, self.repo,
                                           sandbox.ExecutionPolicy("agent_inference"), resources)
            self.assertNotEqual(opts["user"], 0)
            self.assertEqual(opts["extra_groups"], [])
            self.assertNotIn("SECRET", env)
            review = dict(NA_STAGE="REVIEW", NA_RUN_ID="run", NA_BASE_SHA="base", NA_CANDIDATE_SHA="head",
                          NA_VERIFICATION_EVIDENCE_PATH="/state/receipt.json")
            _, env, _ = backend.prepare(["codex"], review | {"SECRET": "unused"}, self.repo,
                                        sandbox.ExecutionPolicy("agent_inference"), resources)
            self.assertEqual({key: env[key] for key in review}, review)
            self.assertNotIn("SECRET", env)

    def test_native_snapshot_survives_replace_and_overwrite_with_shim(self):
        path = self.root / "codex"
        for replace in (True, False):
            shutil.copy("/bin/true", path)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            original = subprocess.Popen

            def change(*args, **kwargs):
                if replace:
                    path.unlink()
                shutil.copy("/bin/false", path)
                return original(*args, **kwargs)

            with patch("subprocess.Popen", change):
                result = ProcessRunner().run([str(path)], self.repo, 2, use_subreaper=True, binary_sha256=digest)
            self.assertEqual(result[0], 0, result)
            self.assertEqual(ProcessRunner().run([str(path)], self.repo, 2, binary_sha256=digest)[0], 126)

    def test_unsupported_pinning_and_timeout(self):
        with patch("sys.platform", "darwin"), patch("subprocess.Popen") as spawn:
            self.assertEqual(ProcessRunner().run(["true"], self.repo, 1, binary_sha256="a"*64)[0], 126)
            spawn.assert_not_called()
        self.assertTrue(ProcessRunner().run("sleep 10 & wait", self.repo, .15, use_subreaper=True)[3])

    def test_invalid_stream_cannot_supply_identity_or_pass(self):
        invocation = guards.CodexInvocation([], "/codex", "a"*64, True, "model")
        start = '{"type":"thread.started","thread_id":"t"}'
        self.assertTrue(guards.verified_actor(guards.extract_actor_provenance(start, invocation=invocation)))
        for raw in ("PASS", "bad", start + "\nPASS", start + "\n{", "```json\n" + start + "\n```",
                    start + '\n{"type":"item.completed"}', start + '\n{"type":"turn.started","type":"turn.completed"}'):
            receipt = guard.heal_protocol_output("REVIEW", raw, 0)
            self.assertEqual(receipt.status, "protocol_recovered_failure")
            self.assertEqual(receipt.raw_sha256, hashlib.sha256(raw.encode()).hexdigest())
            self.assertTrue(receipt.recovered_protocol_failure)
            self.assertFalse(guards.verified_actor(guards.extract_actor_provenance(raw, invocation=invocation)))

    def test_retry_requires_unambiguous_pre_session_failure(self):
        for reason in ("429", "HTTP 503", "Connection reset by peer"):
            self.assertGreater(guard.retry_delay(1, "", reason, {}, unchanged=True, remaining=3), 0)
            for n, output, safe, left in [(3, "", True, 3), (1, "", False, 3), (1, "", True, .01),
                                          (1, "tool output", True, 3)]:
                self.assertIsNone(guard.retry_delay(n, output, reason, {}, unchanged=safe, remaining=left))

    def transport(self, change="", **limits):
        binary = self.root / "codex"
        binary.write_text("#!/bin/sh\n" + change + "\necho '{\"type\":\"error\",\"message\":\"429\","
                          "\"usage\":{\"total_tokens\":7,\"cost_usd\":0.5}}'\nexit 1\n")
        binary.chmod(0o700)
        db = self.root / "state.db"
        opts = OPTIONS | dict(dev_cmd=[str(binary), "exec", "--json"], trusted_codex_bin=binary)
        rc, state = runner.run_workflow(self.repo, db_path=db, **opts, **limits)
        self.assertNotEqual(rc, 0)
        conn = sqlite3.connect(db)
        self.addCleanup(conn.close)
        return state, conn.execute("SELECT count(*) FROM audit_events WHERE event='TRANSPORT_RETRY'").fetchone()[0]

    def test_transient_attempts_billed_and_audited(self):
        state, retries = self.transport()
        self.assertEqual(retries, 2, state.get("error"))
        self.assertEqual(state["usage"]["tokens"], 21)
        self.assertEqual(state["usage"]["cost_usd"], 1.5)

    def test_no_retry_after_effect(self):
        state, retries = self.transport("touch untouched")
        self.assertEqual(retries, 0)
        self.assertTrue((Path(state["worktrees"][0]["path"]) / "untouched").exists())

    def test_no_retry_without_budget(self):
        state, retries = self.transport(max_cost_usd=.75)
        self.assertEqual(retries, 0)
        self.assertEqual(state["usage"]["cost_usd"], .5)

    def test_staged_change_is_not_discarded(self):
        state, retries = self.transport("echo changed >> src/a.py && git add src/a.py")
        wt = Path(state["worktrees"][0]["path"])
        self.assertEqual(retries, 0)
        self.assertIn(b"changed", subprocess.check_output(["git", "diff", "--cached"], cwd=wt))

    def test_committed_effect_is_not_retried(self):
        _, retries = self.transport("echo changed >> src/a.py && git commit -qam changed")
        self.assertEqual(retries, 0)

    def test_mixed_review_rejected_even_without_provenance_requirement(self):
        binary = self.root / "codex"
        binary.write_text("""#!/bin/sh
echo '{"type":"thread.started","thread_id":"x"}'
echo '{"type":"item.completed","item":{"type":"agent_message","text":"PASS"}}'
echo 'unframed'
""")
        binary.chmod(0o700)
        db = self.root / "ledger"
        opts = OPTIONS | dict(review_cmd=[str(binary), "exec", "--json"], trusted_codex_bin=binary)
        rc, state = runner.run_workflow(self.repo, db_path=db, **opts)
        self.assertEqual(rc, runner.EXIT_FAILED)
        self.assertNotIn("REVIEW", state["completed_stages"])
        with runner.StateStore(db, read_only=True) as store:
            receipts = [e["detail"] for e in store.list_audit_events(state["run_id"])
                        if e["event"] == "PROTOCOL_FAILURE"]
            self.assertEqual([r["status"] for r in receipts], ["protocol_recovered_failure"])

    def test_verification_rejects_symlink_escapes(self):
        (self.repo / "link").symlink_to(self.root)
        subprocess.run(["git", "add", "link"], check=True, cwd=self.repo)
        with ExitStack() as resources, self.assertRaises(OSError):
            sandbox._export(self.repo, resources, sandbox.ExecutionPolicy("verification_cmd"))
