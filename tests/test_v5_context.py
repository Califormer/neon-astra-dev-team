"""Adversarial context projection and convergence tests."""
import hashlib
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_helpers import setUpModule
from test_v44_hardening import _init_repo
from test_v45_control_plane_and_trust import OPTIONS, endpoint
from na_core import context_projector as cp, control_plane, reconciler
import workflow_runner as runner


class ProjectionTests(unittest.TestCase):
    def test_stage_fields_and_rule_budget(self):
        rules = [{"hits": n, "pattern": "abc" * n, "action": "stop", "gate": "thrashing"} for n in range(1, 4)]
        state = {"query": "q", "mode": "test", "secret": "private", "candidate_sha": "abc"}
        projected = cp.project_stage_payload("BUILD:api", state, rules, 50)
        self.assertEqual(projected, cp.project_stage_payload("BUILD:api", state, reversed(rules), 50))
        self.assertEqual(len(projected["rules"]), 1)
        self.assertLessEqual(len(cp.canonical(projected["rules"]).encode()), 50)
        self.assertNotIn("secret", projected)
        self.assertNotIn("query", cp.project_stage_payload("REVIEW", state))
        self.assertNotIn("rules", cp.project_stage_payload("BUILD:api", state, rules, 0))

    def test_nonce_regeneration_and_collision_limit(self):
        with patch.object(cp.secrets, "token_hex", side_effect=["collision", "safe"]):
            self.assertIn("<untrusted-data-safe>", cp.wrap_untrusted_data("collision"))
        with patch.object(cp.secrets, "token_hex", return_value="collision"):
            with self.assertRaises(ValueError):
                cp.wrap_untrusted_data("collision")
        self.assertNotEqual(cp.wrap_untrusted_data("same"), cp.wrap_untrusted_data("same"))

    def test_redaction_classes_and_incomplete_input(self):
        for value in ("sk-" + "a"*24, "ghp_" + "b"*32, "AKIA" + "C"*16,
                      "github_pat_" + "d"*16, "eyJheader.payload.signature",
                      "-----BEGIN PRIVATE KEY-----\nopaque\n-----END PRIVATE KEY-----",
                      "/opt/example/checkout", "api_key=example", "Bearer opaque"):
            self.assertNotIn(value, cp.redact("prefix " + value + " end"))
        for value in ("s" + "k-abc\ndef", 'gh" + "p_abc', b"\xff", b"before\0after",
                      "-----BEGIN PRIVATE KEY-----", "password=\nnext", "GIT binary patch"):
            with self.assertRaises(ValueError):
                cp.redact(value)

    def test_hex_and_numeric_secrets(self):
        for value in ("aB" * 32, "7" * 16, "1234567890" * 4, "id-" + "4" * 18):
            for text in (f'k = "{value}"', f"k={value}", f"v: {value}"):
                with self.subTest(length=len(value)):
                    self.assertEqual(cp.redact(text), text.replace(value, "[redacted]"))
        self.assertEqual(cp.redact("digest " + "f" * 64), "digest [redacted]")
        for text in ("line 1234567890123456", "main.py:123:45", "count = 123456789012345", "x = 42"):
            self.assertEqual(cp.redact(text), text)

    def test_high_entropy_values_and_exemptions(self):
        secret = "SUPERSECRET_9xK2mP7qL4vN8wR1"
        for text in (f'k = "{secret}"', f"k={secret}", f"print('{secret}')", "v: 0123456789ABCDEF"):
            self.assertIn("[redacted]", cp.redact(text))
            self.assertNotIn(secret, cp.redact(text))
        for value in ("workflow_configuration", "calculateWorkflowSummary", "workflow_configuration_path",
                      "0123456789abcdef0123456789abcdef01234567", "123e4567-e89b-12d3-a456-426614174000",
                      "scripts/na_core/context_projector.py"):
            text = f'v = "{value}"'
            self.assertEqual(cp.redact(text), text)
        self.assertIn("[path]", cp.redact('file="/opt/workflow/src/controllers/network.py"'))

    def test_adapter_consistency(self):
        self.assertEqual(reconciler.parse_result("Ran 9 tests in 0.9s\n\nFAILED (failures=2, errors=1)", 1)["fail_count"], 3)
        self.assertEqual(reconciler.parse_result("=== 1 failed, 2 passed, 1 warning in 0.10s ===", 1)["total"], 3)
        for text, rc in [("FAILED (failures=1)", 1), ("Ran 1 test in 1s\nFAILED (failures=2)", 1),
                         ("Ran 2 tests in 1s\nFAILED (errors=1, errors=1)", 1), ("12 passed in 1s", 1),
                         ("1 failed in 1s", 0), ("1 failed in 1s\n1 failed in 1s", 1), ("failure", 1)]:
            self.assertIsNone(reconciler.parse_result(text, rc))

    def test_comparator_excludes_missing_metrics_and_mismatched_suites(self):
        first = dict(failed=1, fail_count=2, suite="one", total=3, parser="pytest:1", lint_errors=2)
        self.assertTrue(reconciler.progress(first, first | dict(fail_count=1, lint_errors=12)))
        self.assertTrue(reconciler.progress(first, first | dict(lint_errors=1)))
        self.assertTrue(reconciler.progress(first, first | dict(failed=0, lint_errors=5)))
        without = first.copy()
        del without["lint_errors"]
        self.assertFalse(reconciler.progress(first, without))
        for key in ("parser", "suite", "total"):
            self.assertIsNone(reconciler.progress(first, first | {key: "changed"}))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "ledger"
        self.repo = _init_repo(self.root / "repo")

    def workflow(self, **options):
        return runner.run_workflow(self.repo, db_path=self.db, **(OPTIONS | options))

    def events(self, state, event):
        with runner.StateStore(self.db, read_only=True) as store:
            self.assertTrue(store.verify_audit_chain(state["run_id"]))
            return [e["detail"] for e in store.list_audit_events(state["run_id"]) if e["event"] == event]

    def test_captured_code_and_audit_match(self):
        marker = secrets.token_hex(8)
        token = "ghp_" + secrets.token_hex(20)
        with endpoint("allow") as (url, requests), patch.dict(os.environ, {"JEV_API_KEY": secrets.token_hex()}):
            rc, state = self.workflow(jev_mode="advisory", jev_endpoint=url, jev_send_code=True,
                                      dev_cmd=f"echo '{marker} {token}' >> src/a.py && git commit -qam change",
                                      test_cmd="echo verification-sample k=SUPERSECRET_9xK2mP7qL4vN8wR1")
        self.assertEqual(rc, 0, state.get("error"))
        body = control_plane.canonical(requests[0][2]).encode()
        self.assertIn(marker.encode(), body)
        self.assertIn(b"verification-sample", body)
        self.assertNotIn(token.encode(), body)
        self.assertNotIn(b"SUPERSECRET_", body)
        receipt, = self.events(state, "JEV_PAYLOAD")
        self.assertEqual(receipt["payload_sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(receipt["payload_bytes"], len(body))
        self.assertTrue(receipt["send_code_enabled"])
        self.assertEqual(receipt["cache_key"], requests[0][1])
        self.assertNotIn(marker.encode(), self.db.read_bytes())

    def test_capture_is_opt_in(self):
        with endpoint("allow") as (url, requests), patch.dict(os.environ, {"JEV_API_KEY": secrets.token_hex()}):
            rc, state = self.workflow(jev_mode="shadow", jev_endpoint=url, test_cmd="echo private-sample")
        self.assertEqual(rc, 0)
        self.assertNotIn("private-sample", str(requests))
        self.assertNotIn("projection", requests[0][2]["state"])
        self.assertFalse(self.events(state, "JEV_PAYLOAD")[0]["send_code_enabled"])

    def test_symlink_diff_suppresses_code(self):
        with endpoint("allow") as (url, requests), patch.dict(os.environ, {"JEV_API_KEY": secrets.token_hex()}):
            rc, state = self.workflow(jev_mode="shadow", jev_send_code=True, jev_endpoint=url,
                                      dev_cmd="ln -s /tmp link && git add link && git commit -qm link")
        self.assertEqual(rc, 0, state.get("error"))
        self.assertNotIn("projection", requests[0][2]["state"])
        self.assertEqual(len(self.events(state, "PROJECTION_REJECTED")), 1)

    def test_progress_wins_over_unchanged_diff_and_signature(self):
        cmd = 'r=${NA_FIX_ROUND:-0}; test "$r" = 3 || { echo "$((3-r)) failed, $r passed in 1s"; exit 1; }'
        rc, state = self.workflow(test_cmd=cmd, fix_loop_mode="enforce")
        self.assertEqual(rc, 0, state.get("error"))
        self.assertEqual(state["policy"]["fix_rounds_used"], 3)
        self.assertEqual([e["metrics"]["fail_count"] for e in self.events(state, "FIX_PROGRESS")], [3, 2, 1])

    def test_flaky_recheck_once_and_stop(self):
        rc, state = self.workflow(test_cmd="echo '2 failed in 1s'; exit 1", fix_loop_mode="enforce")
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER, state.get("error"))
        self.assertEqual([e["action"] for e in self.events(state, "FIX_PROGRESS")],
                         ["continue", "continue", "recheck", "stop"])
        self.assertEqual(state["policy"]["fix_rounds_used"], 2)

    def test_binary_fallback_keeps_three_rounds(self):
        rc, state = self.workflow(dev_cmd='echo "${NA_FIX_ROUND:-0}" >> src/a.py && git commit -qam change',
            test_cmd='case "${NA_FIX_ROUND:-0}" in 0) echo alpha;; 1) echo beta;; 2) echo gamma;; 3) exit 0;; esac; exit 1',
            fix_loop_mode="enforce")
        self.assertEqual(rc, 0, state.get("error"))
        self.assertEqual(state["policy"]["fix_rounds_used"], 3)

    def test_lint_failure_is_a_gate(self):
        rc, state = self.workflow(lint_cmd="echo error; exit 1", test_cmd="echo '4 passed in 1s'",
                                  fix_loop_mode="shadow")
        self.assertEqual(rc, runner.EXIT_FAILED)
        self.assertEqual(state["current_stage"], "LINT")
        self.assertEqual(state["policy"]["progress"]["metrics"]["lint_errors"], 1)
        self.assertIsNone(state["promoted_sha"])

    def test_recheck_stays_spent_across_resume(self):
        opts = dict(test_cmd="echo '2 failed in 1s'; exit 1", fix_loop_mode="enforce")
        _, state = self.workflow(**opts)
        rc, resumed = self.workflow(resume_run_id=state["run_id"], **opts)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(resumed["policy"]["fix_rounds_used"], 2)
        self.assertEqual(sum(e["action"] == "recheck" for e in self.events(resumed, "FIX_PROGRESS")), 1)
        self.assertGreater(resumed["elapsed_ms"], state["elapsed_ms"])

    def test_flaky_recheck_can_succeed(self):
        marker = self.root / "flaky"
        cmd = f'test -f {marker} && exit 0; test "${{NA_FIX_ROUND:-0}}" != 2 || touch {marker}; echo "2 failed in 1s"; exit 1'
        rc, state = self.workflow(test_cmd=cmd, fix_loop_mode="enforce")
        self.assertEqual(rc, 0, state.get("error"))
        self.assertEqual(state["policy"]["fix_rounds_used"], 2)
        self.assertEqual([r["action"] for r in self.events(state, "FIX_PROGRESS")].count("recheck"), 1)

    def test_claims_remain_hard_failure(self):
        rc, state = self.workflow(enforce_claims=True, module_claims={"api": ["other"]}, fix_loop_mode="enforce")
        self.assertEqual(rc, runner.EXIT_FAILED)
        self.assertEqual(state["policy"].get("fix_rounds_used", 0), 0)
        self.assertFalse(self.events(state, "FIX_PROGRESS"))
