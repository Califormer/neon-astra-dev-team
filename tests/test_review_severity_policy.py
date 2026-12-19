#!/usr/bin/env python3
"""Tests for --review-block-severity policy override, fail-closed semantics, audit trail, and resume pinning."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from na_core import config as na_config
from na_core.verdict_schema import apply_severity_policy
import workflow_runner as wr


def _init_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True, capture_output=True)
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def _dev_cmd() -> list[str]:
    code = (
        "from pathlib import Path; import subprocess; "
        "Path('app.py').write_text('VALUE = 2\\n', encoding='utf-8'); "
        "subprocess.run(['git', 'add', 'app.py'], check=True); "
        "subprocess.run(['git', 'commit', '-m', 'update'], check=True)"
    )
    return [sys.executable, "-c", code]


def _review_cmd(payload: dict) -> list[str]:
    return [sys.executable, "-c", f"import json; print(json.dumps({payload!r}))"]


class TestReviewSeverityPolicyUnit(unittest.TestCase):
    def test_unit_fail_closed_matrix(self):
        med = {
            "verdict": "BLOCKED",
            "reason_codes": ["NON_ASCII"],
            "findings": [{"severity": "medium", "file": "a.py", "line": 1, "message": "edge"}],
            "summary": "medium only",
        }
        low = {
            "verdict": "BLOCKED",
            "reason_codes": ["STYLE"],
            "findings": [{"severity": "low", "file": "a.py", "line": 1, "message": "nit"}],
            "summary": "low only",
        }
        high = {
            "verdict": "BLOCKED",
            "reason_codes": ["AUTH"],
            "findings": [
                {"severity": "medium", "file": "a.py", "line": 1, "message": "edge"},
                {"severity": "high", "file": "a.py", "line": 2, "message": "bypass"},
            ],
            "summary": "mixed high and medium",
        }
        unknown = {
            "verdict": "BLOCKED",
            "reason_codes": ["CRIT"],
            "findings": [{"severity": "critical", "file": "a.py", "line": 1, "message": "crit"}],
            "summary": "unknown severity",
        }
        missing_sev = {
            "verdict": "BLOCKED",
            "reason_codes": ["NO_SEV"],
            "findings": [{"file": "a.py", "line": 1, "message": "no sev"}],
            "summary": "missing severity",
        }
        empty_findings = {
            "verdict": "BLOCKED",
            "reason_codes": ["EMPTY"],
            "findings": [],
            "summary": "empty findings",
        }
        rejected = {
            "verdict": "REJECTED",
            "reason_codes": ["LOW"],
            "findings": [{"severity": "low", "file": "a.py", "line": 1, "message": "low"}],
            "summary": "rejected not blocked",
        }

        self.assertEqual(apply_severity_policy(med, "any")[0], False)
        self.assertEqual(apply_severity_policy(low, "low")[0], False)
        self.assertEqual(apply_severity_policy(low, "medium")[0], True)
        self.assertEqual(apply_severity_policy(med, "medium")[0], False)
        ok_med_high, meta = apply_severity_policy(med, "high")
        self.assertTrue(ok_med_high)
        self.assertEqual(meta["original_verdict"], "BLOCKED")
        self.assertEqual(meta["review_block_severity"], "high")
        self.assertEqual(meta["overridden_severities"], ["medium"])
        self.assertEqual(apply_severity_policy(high, "high")[0], False)
        self.assertEqual(apply_severity_policy(unknown, "high")[0], False)
        self.assertEqual(apply_severity_policy(missing_sev, "high")[0], False)
        self.assertEqual(apply_severity_policy(empty_findings, "high")[0], False)
        self.assertEqual(apply_severity_policy(rejected, "high")[0], False)


class TestReviewSeverityPolicyEndToEnd(unittest.TestCase):
    def _run_case(self, payload: dict, threshold: str | None) -> tuple[int, dict, Path]:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        repo = Path(td.name)
        _init_repo(repo)
        rc, res = wr.run_workflow(
            repo_path=repo,
            query="update value",
            modules=["core"],
            dev_cmd=_dev_cmd(),
            test_cmd=[sys.executable, "-c", "print('ok')"],
            review_cmd=_review_cmd(payload),
            require_structured_verdict=True,
            review_block_severity=threshold,
        )
        return rc, res, repo

    def test_default_any_blocks_medium_finding(self):
        payload = {
            "verdict": "BLOCKED",
            "reason_codes": ["EDGE_CASE"],
            "findings": [{"severity": "medium", "file": "app.py", "line": 1, "message": "non-ascii"}],
            "summary": "medium finding",
        }
        rc, res, _ = self._run_case(payload, None)
        self.assertNotEqual(rc, 0)
        self.assertEqual(res["status"], "FAILED")

    def test_high_threshold_overrides_medium_and_audits_full_findings(self):
        payload = {
            "verdict": "BLOCKED",
            "reason_codes": ["EDGE_CASE"],
            "findings": [{"severity": "medium", "file": "app.py", "line": 1, "message": "non-ascii"}],
            "summary": "medium finding",
        }
        rc, res, repo = self._run_case(payload, "high")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["status"], "DONE")
        run_id = res["run_id"]

        verdict_file = repo / ".neon-astra" / f"review-verdict-{run_id}.json"
        self.assertTrue(verdict_file.exists())
        saved = json.loads(verdict_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["verdict_payload"]["verdict"], "BLOCKED")
        self.assertEqual(saved["verdict_payload"]["findings"], payload["findings"])
        self.assertTrue(saved["policy_override"]["review_policy_override"])
        self.assertEqual(saved["policy_override"]["original_verdict"], "BLOCKED")
        self.assertEqual(saved["policy_override"]["review_block_severity"], "high")

        conn = sqlite3.connect(repo / ".neon-astra" / "state.db")
        try:
            row = conn.execute(
                "SELECT detail_json FROM audit_events WHERE run_id = ? AND stage = 'REVIEW' AND event = 'STEP_END'",
                (run_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        detail = json.loads(row[0])
        self.assertTrue(detail["review_policy_override"])
        self.assertEqual(detail["original_verdict"], "BLOCKED")
        self.assertEqual(detail["review_block_severity"], "high")
        self.assertEqual(detail["overridden_findings"], payload["findings"])

    def test_high_threshold_still_blocks_unknown_severity(self):
        payload = {
            "verdict": "BLOCKED",
            "reason_codes": ["UNKNOWN_SEV"],
            "findings": [{"severity": "critical", "file": "app.py", "line": 1, "message": "bad"}],
            "summary": "unknown severity must fail closed",
        }
        rc, res, _ = self._run_case(payload, "high")
        self.assertNotEqual(rc, 0)
        self.assertEqual(res["status"], "FAILED")

    def test_resume_rejects_severity_policy_drift(self):
        payload = {
            "verdict": "BLOCKED",
            "reason_codes": ["HIGH_BUG"],
            "findings": [{"severity": "high", "file": "app.py", "line": 1, "message": "real bug"}],
            "summary": "blocked on high",
        }
        rc, res, repo = self._run_case(payload, "any")
        self.assertNotEqual(rc, 0)
        rc2, res2 = wr.run_workflow(
            repo_path=repo,
            query="update value",
            modules=["core"],
            dev_cmd=_dev_cmd(),
            test_cmd=[sys.executable, "-c", "print('ok')"],
            review_cmd=_review_cmd(payload),
            resume_run_id=res["run_id"],
            review_block_severity="high",
        )
        self.assertNotEqual(rc2, 0)
        self.assertIn("--review-block-severity changed", res2["error"])

    def test_toml_config_validation(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "neon-astra.toml"
            cfg.write_text('[defaults]\nreview_block_severity = "high"\n', encoding="utf-8")
            opts = na_config.load_config(cfg, None, {})
            self.assertEqual(opts["review_block_severity"], "high")

            bad = Path(td) / "bad.toml"
            bad.write_text('[defaults]\nreview_block_severity = "critical"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                na_config.load_config(bad, None, {})


if __name__ == "__main__":
    unittest.main()
