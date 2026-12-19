"""Phase 2 admission, resume and online backup contracts."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

if __package__:
    from .test_helpers import PASS_REVIEW, setUpModule
else:
    from test_helpers import PASS_REVIEW, setUpModule

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow_runner as runner
from na_core import config, doctor, ledger, sandbox
from na_core.backup import backup
from na_core.ledger_audit import AuditMixin

PASS = {"status": "PASS", "detail": "ready"}
WARN = {"status": "WARN", "detail": "unavailable"}


class PhaseTwo(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.root / "repo"
        runner._init_temp_git_repo(self.repo)
        self.db = self.root / "source.db"
        self.anchor = self.root / "anchor.json"
        self.out = self.root / "copy.db"

    def cli(self, *args, script="workflow_runner.py", check=True):
        return subprocess.run([sys.executable, SCRIPTS / script, *args], cwd=self.repo,
                              capture_output=True, text=True, check=check)

    def workflow(self, **options):
        return runner.run_workflow(self.repo, db_path=self.db, dev_cmd="exit 1", test_cmd="true",
                                   review_cmd=PASS_REVIEW, **options)

    def test_starter(self):
        self.cli("init")
        path = self.repo / "neon-astra.toml"
        self.assertEqual(config.load_config(path)["sandbox_backend"], "auto")
        path.write_text("invalid!")
        self.assertNotEqual(self.cli("init", check=False).returncode, 0)
        self.assertEqual(path.read_text(), "invalid!")
        self.assertTrue(json.loads(self.cli("--doctor", "--json").stdout)["ok"])
        self.cli("init", "--output", path, "--force")
        self.assertEqual(config.load_config(path, cli={"mode": "optimization_loop"})["mode"], "optimization_loop")

    def test_doctor(self):
        result = json.loads(self.cli("--doctor", "--json", "--db", self.db, "--audit-anchor-file", self.anchor).stdout)
        for name in ("python", "git", "worktree", "sqlite_wal", "repo", "git_common_dir", "db", "anchor",
                     "bubblewrap", "docker"):
            self.assertIn(result["checks"][name]["status"], ("PASS", "WARN", "UNKNOWN"))
        with patch.object(sandbox, "_tool", return_value="/bin/false"):
            for name in ("bubblewrap", "docker"):
                self.assertEqual(doctor.probe_sandbox(name)["status"], "WARN")
        with patch.object(sys, "platform", "darwin"), patch.object(doctor, "_run", return_value=
                f"disk on / (apfs, local)\nshare on {self.root.resolve()} (smbfs, nodev)"):
            self.assertEqual(doctor.filesystem_type(self.db), "smbfs")

    def test_network_admission(self):
        for path, fs in zip((self.repo, self.repo / ".git", self.db, self.anchor), ("nfs4", "cifs", "fuse.sshfs", "smbfs")):
            with self.subTest(path=path), patch.object(doctor, "filesystem_type",
                    side_effect=lambda p: fs if p == path else "ext4"):
                code, state = self.workflow(audit_anchor_file=self.anchor)
                self.assertEqual(code, runner.EXIT_USAGE)
                self.assertIn("--allow-network-fs", state["error"])
                self.assertFalse(self.db.exists())
        with patch.object(doctor, "filesystem_type", return_value="nfs"):
            self.workflow(allow_network_fs=True)
        with ledger.StateStore(self.db) as store:
            self.assertTrue(store.load_run()["policy"]["allow_network_fs"])

    def test_auto_and_required(self):
        with patch.object(doctor, "probe_sandbox", return_value=WARN):
            code, state = self.workflow(require_sandbox=True)
            self.assertEqual(code, runner.EXIT_USAGE)
            self.assertIn("--require-sandbox", state["error"])
            _, state = self.workflow(sandbox_backend="auto")
            self.assertEqual(state["policy"]["sandbox_posture"]["resolved"], "local")

    def test_pinned_before_construction_and_rollback(self):
        original = sandbox.configure_backend

        def construct(*args):
            with closing(sqlite3.connect(self.db)) as db:
                policy = json.loads(db.execute("SELECT policy_json FROM runs").fetchone()[0])
            self.assertEqual(policy["sandbox"], ["docker", "checks", None])
            self.assertTrue(policy["require_sandbox"])
            return original(*args)

        with patch.object(doctor, "probe_sandbox", side_effect=[WARN, PASS]), \
                patch.object(sandbox, "configure_backend", side_effect=construct) as factory:
            _, state = self.workflow(sandbox_backend="auto", docker_image="checks", require_sandbox=True)
            factory.assert_called_once()
        posture = state["policy"]["sandbox_posture"]
        self.assertEqual([posture[k] for k in ("requested", "resolved", "verification", "agent_inference",
                                             "shell_commands")], ["auto", "docker", "docker", "local", "local"])
        self.assertTrue(posture["selection_reason"])
        with patch.object(doctor, "probe_sandbox", return_value=WARN) as probe, \
                patch.object(sandbox, "configure_backend") as factory:
            code, failed = self.workflow(resume_run_id="latest")
            self.assertEqual(code, runner.EXIT_USAGE, failed.get("error"))
            self.assertIn("docker sandbox unavailable", failed["error"])
            probe.assert_called_once_with("docker", "checks", None)
            factory.assert_not_called()
            with ledger.StateStore(self.db) as store:
                saved = store.load_run()
                saved["policy"]["pending_rollback"] = {"to_sha": saved["pre_merge_sha"]}
                store.save_run(saved, audit={"stage": "RELEASE", "event": "ROLLBACK_INTENT"})
            probe.reset_mock()
            code, recovered = self.workflow(resume_run_id="latest")
            self.assertEqual(code, runner.EXIT_ROLLED_BACK, recovered.get("error"))
            probe.assert_not_called()
            factory.assert_not_called()

    def test_live_wal_and_anchor(self):
        _, state = self.workflow(audit_anchor_file=self.anchor)
        run_id = state["run_id"]
        anchor_copy = self.root / "copy.json"
        with ledger.StateStore(self.db, audit_anchor_file=self.anchor) as store:
            store.conn.execute("PRAGMA wal_autocheckpoint=0")
            store.save_run(state, audit={"stage": "TEST", "event": "LIVE"})
            self.assertGreater(Path(f"{self.db}-wal").stat().st_size, 0)
            before = self.anchor.read_bytes()
            entered = Event()
            lock = AuditMixin._locked_anchors

            def observe(obj):
                entered.set()
                return lock(obj)

            with ThreadPoolExecutor() as pool, patch.object(AuditMixin, "_locked_anchors", observe):
                with store._locked_anchors():
                    entered.clear()
                    future = pool.submit(backup, self.db, self.out, self.anchor, anchor_copy)
                    self.assertTrue(entered.wait(5))
                    self.assertFalse(future.done())
                future.result(timeout=10)
            self.assertEqual(self.anchor.read_bytes(), before)
            store.save_run(state, audit={"stage": "TEST", "event": "LATER"})
        with ledger.StateStore(self.out, audit_anchor_file=anchor_copy) as copy:
            self.assertTrue(copy.verify_audit_chain(run_id))
            self.assertTrue(copy.has_audit_event(run_id, "TEST", "LIVE"))
            self.assertFalse(copy.has_audit_event(run_id, "TEST", "LATER"))
            self.assertEqual(copy.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_concurrent_writes(self):
        self.workflow()
        ready, stop = Event(), Event()

        def writer():
            with closing(sqlite3.connect(self.db)) as db:
                db.execute("CREATE TABLE samples(value INTEGER PRIMARY KEY)")
                while not stop.is_set():
                    with db:
                        db.execute("INSERT INTO samples DEFAULT VALUES")
                    ready.set()
                    stop.wait(0.002)

        with ThreadPoolExecutor() as pool:
            future = pool.submit(writer)
            try:
                self.assertTrue(ready.wait(5))
                backup(self.db, self.out)
            finally:
                stop.set()
            future.result()
        with closing(sqlite3.connect(self.out)) as db:
            self.assertGreater(db.execute("SELECT count(*) FROM samples").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_backup_cli_and_tamper(self):
        self.workflow()
        args = ("backup", "--db", self.db, "--output", self.out, "--verify")
        self.assertIn("Verified", self.cli(*args, script="workflow_report.py").stdout)
        before = self.out.read_bytes()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE audit_events SET event='changed'")
        with self.assertRaisesRegex(ValueError, "audit chain"):
            backup(self.db, self.out)
        self.assertEqual(self.out.read_bytes(), before)

    def test_backup_aliases(self):
        key = self.root / "key"
        key.write_bytes(os.urandom(32))
        key.chmod(0o600)
        self.workflow(audit_anchor_file=self.anchor, audit_hmac_key_file=key)
        link = self.root / "link"
        link.symlink_to(self.db)
        hard = self.root / "hard"
        os.link(self.db, hard)
        for target in (self.db, Path(f"{self.db}-wal"), Path(f"{self.db}-shm"), key, self.anchor, link, hard):
            with self.subTest(target=target):
                with self.assertRaisesRegex(ValueError, "aliases"):
                    backup(self.db, target, self.anchor, key_file=key)
                with self.assertRaisesRegex(ValueError, "aliases"):
                    backup(self.db, self.out, self.anchor, target, key)
        backup(self.db, self.out, self.anchor, key_file=key)
        self.assertTrue(Path(f"{self.out}.anchor.json").exists())
