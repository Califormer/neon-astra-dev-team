"""Live Git, v4.5 SQLite and local-only control-plane boundary checks."""
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import evolve_adapter
import verify_workflow_gate as gate
import workflow_mount
import workflow_runner as runner
from na_core import config, control_plane as cp, git_cas, guards, ledger_audit
from na_core.ledger import LedgerTamperError, StateStore, load_audit_key
from na_core.stages import build


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "state.db"
        self.repo = self.root / "repo"
        self.anchor = self.root / "anchor"
        self.rid = "45abcdef"
        self.event = {"stage": "INIT", "event": "TEST_EVENT"}

    def fixture(self):
        sql = Path(__file__).with_name("fixtures").joinpath("v45.sql").read_text()
        with sqlite3.connect(self.db) as conn:
            conn.executescript(sql)
        conn.close()
        with StateStore(self.db) as store:
            return store.load_run(self.rid)

    def test_v45_resume_with_first_anchor_missing(self):
        require_local_git_config()
        base = runner._init_temp_git_repo(self.repo)
        self.fixture()
        with StateStore(self.db) as store:
            store.conn.execute("UPDATE runs SET repo=?,pre_merge_sha=?", (str(self.repo), base))
            store.conn.commit()
            row = store.conn.execute("SELECT * FROM audit_events").fetchone()
            self.assertTrue(store.verify_audit_chain(self.rid))
        cmd = [sys.executable, SCRIPTS / "workflow_runner.py", "--db", self.db, "--repo", self.repo,
               "--resume", self.rid, "--audit-anchor-file", self.anchor, "--test-cmd", "true",
               "--dev-cmd", "echo ok > result && git add result && git commit -qm build",
               "--review-cmd", PASS_REVIEW]
        result = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout)["status"], "DONE")
        with StateStore(self.db, read_only=True, audit_anchor_file=self.anchor) as store:
            self.assertEqual(dict(row), dict(store.conn.execute("SELECT * FROM audit_events ORDER BY id").fetchone()))
            self.assertTrue(store.verify_audit_chain(self.rid))

    def test_first_and_midrun_crashes_read_only_verify_and_explicit_repair(self):
        state = self.fixture()
        state["run_id"] = "signed"
        key_file = self.root / "audit"
        key_file.write_bytes(secrets.token_bytes(32))
        key_file.chmod(0o600)
        key = load_audit_key(key_file)
        for count in (1, 2):
            with StateStore(self.db, hmac_key=key, audit_anchor_file=self.anchor) as store:
                self.assertEqual(store.conn.execute("PRAGMA synchronous").fetchone()[0], 2)
                with patch.object(ledger_audit, "_write_anchors", side_effect=OSError("lost publication")):
                    with self.assertRaisesRegex(OSError, "lost publication"):
                        store.save_run(state, audit=self.event)
                self.assertEqual(store._anchor("signed")["audit_count"], count)
            before = self.anchor.read_bytes() if self.anchor.exists() else None
            with StateStore(self.db, read_only=True, hmac_key=key, audit_anchor_file=self.anchor) as store:
                self.assertFalse(store.verify_audit_chain("signed"))
                with self.assertRaises(ValueError):
                    store.repair_audit_anchor("signed")
            self.assertEqual(self.anchor.read_bytes() if self.anchor.exists() else None, before)
            subprocess.run([sys.executable, SCRIPTS / "workflow_report.py", "repair-anchor",
                            "--state-db", self.db, "--run-id", "signed", "--audit-anchor-file", self.anchor,
                            "--audit-hmac-key-file", key_file], capture_output=True, check=True)
            with StateStore(self.db, hmac_key=key, audit_anchor_file=self.anchor) as store:
                self.assertTrue(store.verify_audit_chain("signed"))
                self.assertFalse(store.repair_audit_anchor("signed"))
        original = self.anchor.read_bytes()
        with StateStore(self.db, audit_anchor_file=self.anchor) as store:
            store.conn.execute("UPDATE runs SET audit_chain_alg='sha256' WHERE run_id='signed'")
            store.conn.commit()
            with self.assertRaises(LedgerTamperError):
                store.repair_audit_anchor("signed")
        self.assertEqual(self.anchor.read_bytes(), original)

    def test_unsigned_empty_init_and_unsafe_gaps(self):
        state = self.fixture()
        state["run_id"] = "empty"
        with StateStore(self.db, audit_anchor_file=self.anchor) as store:
            with patch.object(ledger_audit, "_write_anchors", side_effect=OSError):
                with self.assertRaises(OSError):
                    store.save_run(state)
            self.assertTrue(store.repair_audit_anchor("empty"))
            zero = self.anchor.read_bytes()
            store.save_run(state, audit=self.event)
            one = json.loads(self.anchor.read_text())
            store.save_run(state, audit=self.event)
            two = json.loads(self.anchor.read_text())
            self.anchor.write_bytes(zero)
            with self.assertRaises(LedgerTamperError):
                store.repair_audit_anchor("empty")
            for record in (one["empty"] | {"audit_head": "0"*64}, two["empty"] | {"audit_count": 3},
                           one["empty"] | {"audit_chain_alg": "hmac-sha256"}, None):
                self.anchor.write_text(json.dumps({"empty": record}))
                with self.assertRaises(LedgerTamperError):
                    store.repair_audit_anchor("empty")
                self.assertEqual(json.loads(self.anchor.read_text())["empty"], record)

    def test_credentials_exact_modes_and_precedence(self):
        path = self.root / "credential"
        raw = secrets.token_bytes(20) + b"\n"
        path.write_bytes(raw)
        for mode in (0o400, 0o640, 0o700, 0o644):
            path.chmod(mode)
            for loader in (load_audit_key, cp._api_key):
                with self.assertRaisesRegex(ValueError, "0600"):
                    loader(path)
        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "32 bytes"):
            load_audit_key(path)
        raw = secrets.token_bytes(31) + b"\n"
        path.write_bytes(raw)
        self.assertTrue(load_audit_key(path) == raw)
        path.write_text("JEV_API_KEY=" + secrets.token_hex())
        with patch.dict(os.environ, {"JEV_API_KEY": secrets.token_hex()}):
            self.assertTrue(cp._api_key(path) == os.environ["JEV_API_KEY"])
            os.environ.pop("JEV_API_KEY")
            self.assertTrue(bool(cp._api_key(path)))
            with self.assertRaises(ValueError):
                cp.ControlPlane(None, "", mode="advisory", endpoint="https://example.invalid")

    def test_child_allowlist_and_cli(self):
        require_local_git_config()
        private = {"AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "OPENAI_API_KEY", "JEV_API_KEY",
                   "NA_AUDIT_HMAC_KEY_FILE", "UNRELATED", "HTTPS_PROXY"}
        runner._init_temp_git_repo(self.repo)
        with patch.dict(os.environ, {k: "forbidden" for k in private} | {"OPT_IN": "ok"}):
            self.assertFalse(private.intersection(guards.child_environment()))
            self.assertNotIn("OPT_IN", guards.child_environment())
            self.assertEqual(guards.child_environment("OPT_IN")["OPT_IN"], "ok")
            os.environ.pop("NA_AUDIT_HMAC_KEY_FILE")
            result = subprocess.run([sys.executable, SCRIPTS / "workflow_runner.py", "--repo", self.repo,
                                     "--allow-env", "OPT_IN", "--test-cmd", 'test "$OPT_IN" = ok && test -z "$UNRELATED"',
                                     "--dev-cmd", "echo change >> README.md && git commit -qam build",
                                     "--review-cmd", PASS_REVIEW], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_advisory_projection_alias_and_error_policy(self):
        with patch.dict(os.environ, {"JEV_BASE_URL": "https://example.invalid/v1/"}):
            for url in (None, "https://example.invalid", "https://example.invalid/v1/systemone/"):
                self.assertEqual(cp.normalize_endpoint(url), "https://example.invalid/v1/systemone")
        for url in ("http://invalid.example", "https://name@invalid.example", "https://invalid.example/?x=y"):
            with self.assertRaises(ValueError):
                cp.normalize_endpoint(url)
        config_file = self.root / "config.json"
        config_file.write_text(json.dumps({"fix_loop_mode":"enforce", "jev_url":"https://example.invalid"}))
        with self.assertWarns(FutureWarning):
            opts = config.load_config(config_file, cli={"control_plane_mode":"off"})
        self.assertEqual(opts, {"fix_loop_mode":"off", "jev_endpoint":"https://example.invalid"})
        with StateStore(self.db) as store, patch.dict(os.environ, {"JEV_API_KEY": secrets.token_hex()}):
            plane = cp.ControlPlane(store, "run", mode="advisory", endpoint="https://example.invalid",
                                    on_error="local_fallback")
            with patch.object(plane, "_ask", side_effect=TimeoutError) as ask:
                plane.decide("thrashing", {"failure_signature": "b"*64})
                ask.assert_not_called()
                result = plane.decide("thrashing", {"stage":"TEST", "failure_signature": "a"*64,
                                      "failure":"AssertionError test_one /opt/example/private password=hidden"})
                self.assertEqual(result.action, "allow_continue")
                summary = json.loads(ask.call_args.args[0])["summary"]
                self.assertIn("test_one", summary)
                self.assertIn("AssertionError", summary)
                self.assertLessEqual(len(summary), 1024)
                self.assertNotRegex(summary, r"hidden|private|a{64}")

    def test_six_git_callers_disable_hooks_and_fsmonitor(self):
        require_local_git_config()
        sha = runner._init_temp_git_repo(self.repo)
        marker = self.root / "invoked"
        hook = self.repo / ".git/hooks/reference-transaction"
        hook.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
        hook.chmod(0o700)
        args = ["update-ref", "refs/heads/probe", sha]
        probe = subprocess.run(["git", *args], cwd=self.repo, capture_output=True)
        if probe.returncode or not marker.exists():
            self.skipTest("Git cannot run repository-local reference-transaction hooks")
        marker.unlink()
        for i, module in enumerate((git_cas, build, guards, workflow_mount, gate, evolve_adapter)):
            with self.subTest(module=module.__name__):
                cmd = module.git_command("update-ref", f"refs/heads/probe{i}", sha)
                self.assertIn("core.fsmonitor=false", cmd)
                subprocess.run(cmd, cwd=self.repo, check=True)
                self.assertFalse(marker.exists())
        git_cas._git(self.repo, ["update-ref", "refs/heads/from-core", sha])
        self.assertEqual(workflow_mount._run_git(self.repo, ["update-ref", "refs/heads/mount", sha]).returncode, 0)
        self.assertEqual(gate._run_git_bytes(self.repo, ["update-ref", "refs/heads/gate", sha]).returncode, 0)
        self.assertFalse(marker.exists())
