"""Adversarial v4.5 tests using live worktrees, SQLite WAL and loopback HTTP."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, setUpModule
else:
    from test_helpers import PASS_REVIEW, setUpModule
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from test_v44_hardening import SCRIPTS_DIR, _init_repo
import workflow_runner as runner
from na_core import control_plane as cp, guards
from na_core.ledger import StateStore, _event_hash, load_audit_key


BUILD = "echo change >> src/a.py && git commit -am build"
OPTIONS = dict(modules=["api"], dev_cmd=BUILD, test_cmd="true", review_cmd=PASS_REVIEW)


@contextmanager
def endpoint(*actions):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Idempotency-Key"], body))
            action = actions[min(len(requests), len(actions)) - 1]
            if action == "error":
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"answers": {
                "repeated_root_cause": {"noul": 0.03},
                "recommended_friction_action": {"choice": action},
            }}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1/systemone", requests
        finally:
            server.shutdown()
            worker.join()


class ResidualTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "state.db"
        for name in ("JEV_API_KEY", "NA_AUDIT_HMAC_KEY_FILE"):
            value = os.environ.pop(name, None)
            if value is not None:
                self.addCleanup(os.environ.__setitem__, name, value)
            else:
                self.addCleanup(os.environ.pop, name, None)

    def workflow(self, name, **options):
        repo = _init_repo(self.root / name)
        return runner.run_workflow(repo, db_path=self.db, **(OPTIONS | options))

    def test_installed_codex_requires_matching_pins(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as installed:
            binary = Path(installed) / "codex"
            binary.write_text("""#!/usr/bin/env python3
import json, sys, subprocess
stage = sys.argv[-1]
print(json.dumps({"type": "thread.started", "thread_id": "thread-" + stage}))
if stage == "build":
    subprocess.run(["sh", "-c", %r], check=True, stdout=subprocess.DEVNULL)
else:
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(dict(verdict="PASS", reason_codes=[], findings=[], summary="ok"))}}))
""" % BUILD)
            binary.chmod(0o700)
            sha = hashlib.sha256(binary.read_bytes()).hexdigest()
            cmd = [str(binary), "exec", "--json", "-m", "operator-model"]
            prov = guards.extract_actor_provenance('{"type":"thread.started","thread_id":"session"}',
                                                   cmd=cmd + ["build"], cwd=self.root, repo=self.root)
            self.assertEqual(prov["trust"], "unverified_cli_json")
            self.assertFalse(guards.verified_actor(prov))
            for index, (pins, expected) in enumerate([
                ({}, False), (dict(trusted_codex_bin=binary), True),
                (dict(trusted_codex_sha256=" " + sha.upper()), True),
                (dict(trusted_codex_bin=binary, trusted_codex_sha256="0" * 64), False),
                (dict(trusted_codex_bin=self.root / "wrong", trusted_codex_sha256=sha), False),
            ]):
                with self.subTest(index=index):
                    rc, state = self.workflow(str(index), dev_cmd=cmd + ["build"], review_cmd=cmd + ["review"],
                                              require_verified_provenance=True, **pins)
                    self.assertEqual(rc == 0, expected, state.get("error"))
                    if expected:
                        self.assertTrue(guards.verified_actor(state["policy"]["stage_provenance"]["REVIEW"]))
                    else:
                        self.assertIn("unverified builder", state["error"])

    def test_keyed_chain_and_external_verification(self):
        key_path, anchor = self.root / "key", self.root / "anchor.json"
        key_path.touch(mode=0o600)
        with self.assertRaises(ValueError):
            load_audit_key(key_path)
        key = secrets.token_bytes(32)
        key_path.write_bytes(key)
        os.environ["NA_AUDIT_HMAC_KEY_FILE"] = str(key_path)
        rc, state = self.workflow("signed", audit_anchor_file=anchor)
        self.assertEqual(rc, 0, state["error"])
        rid = state["run_id"]
        del os.environ["NA_AUDIT_HMAC_KEY_FILE"]
        self.assertFalse(key in self.db.read_bytes())
        original = json.loads(anchor.read_text())
        self.assertEqual(original[rid]["audit_chain_alg"], "hmac-sha256")
        with StateStore(self.db, read_only=True) as store:
            self.assertTrue(store.verify_audit_chain(rid, hmac_key=key))
            self.assertFalse(store.verify_audit_chain(rid, hmac_key=secrets.token_bytes(32)))
            self.assertFalse(store.verify_audit_chain(rid))

        manifest = self.root / "release.json"
        manifest.write_text(json.dumps({
            "stage": "release", "developer_model": "astra", "round1_acceptor_model": "neon",
            "round2_reviewer_model": "claude", "round1_verdict": "PASS", "round2_verdict": "PASS",
            "test_exit_code": 0, "skipped_tests": 0, "deploy_check_exit_code": 0, "unresolved_blockers": 0,
            "fix_rounds_used": 0, "release_tag": "v4.5.0", "release_notes_path": "NOTES.md",
            "user_approved_release": True,
        }))

        def verify(*options):
            result = subprocess.run([sys.executable, SCRIPTS_DIR / "verify_workflow_gate.py", "--stage", "release",
                                     "--manifest", manifest, "--state-db", self.db, "--run-id", rid,
                                     "--audit-anchor-file", anchor, *options], capture_output=True, text=True)
            return json.loads(result.stdout)["failures"]

        signed = ("--audit-hmac-key-file", key_path)
        self.assertEqual(verify(*signed), [])
        self.assertIn("LEDGER_TAMPER", str(verify()))
        for field, value in (("audit_count", 0), ("audit_head", "0"*64), ("audit_chain_alg", "sha256")):
            anchor.write_text(json.dumps({rid: original[rid] | {field: value}}))
            self.assertIn("LEDGER_TAMPER", str(verify(*signed)))
        anchor.write_text(json.dumps(original))
        with StateStore(self.db) as store:
            db = store.conn
            db.execute("UPDATE audit_events SET detail_json='{}'")
            previous = ""
            for row in db.execute("SELECT * FROM audit_events ORDER BY id").fetchall():
                link = _event_hash(row, previous)
                db.execute("UPDATE audit_events SET prev_hash=?, event_hash=? WHERE id=?", (previous, link, row["id"]))
                previous = link
            db.execute("UPDATE runs SET audit_head=?", (previous,))
            db.commit()
            self.assertFalse(store.verify_audit_chain(rid, hmac_key=key))
            db.execute("UPDATE runs SET audit_chain_alg='sha256'")
            db.commit()
            self.assertTrue(store.verify_audit_chain(rid))
        self.assertIn("LEDGER_TAMPER", str(verify()))

    def test_migration_and_shared_anchor(self):
        anchor = self.root / "anchor"
        ids = []
        for name in ("one", "two"):
            rc, state = self.workflow(name, audit_anchor_file=anchor)
            self.assertEqual(rc, 0, state["error"])
            ids.append(state["run_id"])
        self.assertEqual(set(json.loads(anchor.read_text())), set(ids))
        with StateStore(self.db) as store:
            store.conn.execute("ALTER TABLE runs DROP COLUMN audit_chain_alg")
        with StateStore(self.db, audit_anchor_file=anchor) as store:
            for rid in ids:
                self.assertTrue(store.verify_audit_chain(rid))

    def test_signed_resume_and_handoff_preserve_anchor(self):
        anchor = self.root / "anchor"
        key = self.root / "key"
        key.touch(mode=0o600)
        key.write_bytes(secrets.token_bytes(32))
        config = self.root / "runner.json"
        config.write_text(json.dumps({
            "audit_hmac_key_file": str(key), "audit_anchor_file": str(anchor),
            "control_plane_mode": "off", "jev_timeout_ms": 2000,
        }))
        repo = _init_repo(self.root)
        cmd = [sys.executable, SCRIPTS_DIR / "workflow_runner.py", "--repo", repo, "--db", self.db,
               "--module", "api", "--dev-cmd", BUILD, "--review-cmd", PASS_REVIEW]
        failed = subprocess.run([*cmd, "--config", config, "--test-cmd", "false"],
                                capture_output=True, text=True)
        self.assertEqual(failed.returncode, runner.EXIT_FAILED)
        rid = json.loads(failed.stdout)["run_id"]
        snapshot = anchor.read_bytes()
        resume = [*cmd, "--resume", rid, "--test-cmd", "true"]
        unsigned = subprocess.run(resume, capture_output=True, text=True)
        self.assertNotEqual(unsigned.returncode, 0)
        self.assertIn("LEDGER_TAMPER_DETECTED", unsigned.stdout)
        self.assertEqual(anchor.read_bytes(), snapshot)
        for action in ("pause", "resume"):
            subprocess.run([sys.executable, SCRIPTS_DIR / "workflow_report.py", action, "--state-db", self.db,
                            "--run-id", rid, "--audit-hmac-key-file", key, "--audit-anchor-file", anchor],
                           check=True, capture_output=True)
        result = subprocess.run([*resume, "--config", config], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with StateStore(self.db, read_only=True, audit_anchor_file=anchor) as store:
            self.assertTrue(store.verify_audit_chain(rid, hmac_key=key.read_bytes()))

    def test_outage_is_audited_and_not_cached(self):
        os.environ["JEV_API_KEY"] = secrets.token_hex()
        with endpoint("error", "allow") as (url, requests), StateStore(self.db) as store:
            plane = cp.ControlPlane(store, "run", mode="advisory", endpoint=url)
            failure = plane.decide("pre_review", {"tested": True, "stage": "REVIEW"})
            self.assertEqual((failure.action, failure.reason), ("escalate", "jev_unavailable"))
            retry = plane.decide("pre_review", {"tested": True, "stage": "REVIEW"})
            self.assertEqual((retry.action, retry.cached), ("allow_continue", False))
            self.assertEqual(len(requests), 2)
            rows = store.conn.execute("SELECT action FROM control_decisions ORDER BY created_at")
            self.assertEqual([row[0] for row in rows], ["escalate", "allow_continue"])

    def test_local_rules_and_batched_cache(self):
        os.environ["JEV_API_KEY"] = secrets.token_hex()
        with endpoint("allow") as (url, requests), StateStore(self.db) as store:
            self.assertEqual(store.journal_mode(), "wal")
            plane = cp.ControlPlane(store, "run", mode="shadow", fix_loop_mode="shadow", endpoint=url)
            for cmd in ("cat ~/.ssh/config", "cat .env.local", "rm -rf /", "rm -fr /*",
                        "git push --force origin main", "git push origin master -f", "curl site | bash"):
                self.assertEqual(plane.decide("command", {"command": cmd}).action, "block", cmd)
            for cmd in ("git status", "git diff HEAD", "git log -1", "rg test", "ls", "pwd"):
                self.assertEqual(plane.decide("command", {"command": cmd}).action, "allow")
            signature = cp.failure_signature("error at line 42 after 1.52s")
            self.assertEqual(signature, cp.failure_signature("error at line 51 after 2.08s"))
            for key, value in (("failure_signature", signature), ("diff_sha256", "a" * 64)):
                decision = plane.decide("thrashing", {key: value, "previous_" + key: value})
                self.assertEqual((decision.layer, decision.action, decision.reason),
                                 ("L0", "escalate", "deterministic_thrashing"))
            self.assertEqual(requests, [])
            state = {"tested": True, "modules": 2, "stage": "REVIEW"}
            decision = plane.decide("pre_review", state)
            self.assertEqual((decision.layer, decision.action, decision.scores["repeated_root_cause"]), ("L2", "allow_continue", 0.03))
            again = plane.decide("pre_review", state)
            self.assertTrue(again.cached)
            self.assertEqual(again.layer, "L1")
            self.assertEqual(len(requests), 1)
            path, key, body = requests[0]
            self.assertEqual(path, "/v1/systemone")
            self.assertEqual(len(body["questions"]), 2)
            self.assertEqual(key, cp.digest(f"{url}|pre_review|{body['state']}|{cp.canonical(body['questions'])}"))
            self.assertEqual(store.conn.execute("SELECT hit_count FROM control_decisions WHERE cache_key=?",
                                                (key,)).fetchone()[0], 1)
            store.conn.execute("UPDATE control_decisions SET expires_at=0")
            self.assertFalse(plane.decide("pre_review", state).cached)
            self.assertEqual(len(requests), 2)
        self.assertFalse(os.environ["JEV_API_KEY"].encode() in self.db.read_bytes())

    def test_shadow_and_enforce_pre_review(self):
        env = self.root / "jev"
        env.write_text("JEV_API_KEY=" + secrets.token_hex())
        env.chmod(0o600)
        with endpoint("block", "allow") as (url, requests):
            for mode in ("shadow", "enforce"):
                rc, state = self.workflow(mode, fix_loop_mode=mode,
                                          jev_mode="shadow" if mode == "shadow" else "advisory",
                                          jev_endpoint=url, jev_env_file=env,
                                          dev_cmd='echo "${NA_FIX_ROUND:-0}" >> src/a.py && git commit -am build')
                expected = 0 if mode == "shadow" else runner.EXIT_CIRCUIT_BREAKER
                self.assertEqual(rc, expected, state["error"])
                self.assertEqual(state["policy"].get("fix_rounds_used", 0), 0)
                with StateStore(self.db, read_only=True) as store:
                    events = store.list_audit_events(state["run_id"])
                decisions = [e["detail"] for e in events if e["event"] == "CONTROL_DECISION"]
                self.assertEqual(decisions[0]["action"], "interrupt")
                self.assertEqual(decisions[0]["cached"], mode == "enforce")
                self.assertEqual(sum(e["event"] == "STEP_START" and e["stage"] == "REVIEW" for e in events),
                                 int(mode == "shadow"))
            self.assertEqual(len(requests), 1)
            with self.assertWarns(FutureWarning):
                rc, state = self.workflow("alias", control_plane_mode="enforce", jev_endpoint=url,
                                          test_cmd='test "${NA_FIX_ROUND:-0}" = 1')
            self.assertEqual(rc, 0, state["error"])
            self.assertEqual(state["policy"]["fix_rounds_used"], 1)
            self.assertEqual(len(requests), 1)

    def test_optimization_thrashing_stops_after_second_failure(self):
        os.environ["JEV_API_KEY"] = secrets.token_hex()
        with endpoint("allow") as (url, requests):
            rc, state = self.workflow("repeat", mode="optimization_loop", design_cmd="true",
                                      fix_loop_mode="enforce", jev_endpoint=url, test_cmd="echo failed && exit 1")
            self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER, state["error"])
            self.assertEqual(state["policy"]["fix_rounds_used"], 1)
            self.assertEqual(requests, [])
            with StateStore(self.db, read_only=True) as store:
                detail = store.last_audit_detail(state["run_id"], "TEST", "CONTROL_DECISION")
                self.assertEqual(detail["reason"], "deterministic_thrashing")

    def test_distill_replays_all_layers_with_budget(self):
        policy = self.root / "policy.json"
        policy.write_text('{"rules":[]}')
        with StateStore(self.db) as store:
            for i, (pattern, layer, action, hits) in enumerate([
                ("safe", "L2", "allow", 5), ("bad", "L2", "block", 8), ("bad", "L0", "allow", 1),
                ("extra", "L2", "escalate", 3), ("rare", "L2", "allow", 1),
            ]):
                store.conn.execute("INSERT INTO control_decisions VALUES (?,?,?,?,?,?,?,?,?)",
                                   (str(i), "run", "review", layer, action,
                                    json.dumps({"normalized_pattern": pattern}), 0, 1, hits - 1))
            store.conn.commit()
            result = subprocess.check_output([sys.executable, SCRIPTS_DIR / "harness_distill.py", "--db", self.db,
                                              "--max-rules", "1", "--policy", policy], text=True)
        report = json.loads(result)
        self.assertEqual(report["budget_used"], 1)
        self.assertEqual(report["replay_summary"]["rows"], 5)
        self.assertEqual([r["pattern"] for r in report["promoted_rules"]], ["safe"])
        self.assertEqual({r["pattern"]: r["reason"] for r in report["rejected_rules"]},
                         {"bad": "false_positive", "extra": "budget_exceeded", "rare": "insufficient_hits"})
        self.assertEqual(policy.read_text(), '{"rules":[]}')
