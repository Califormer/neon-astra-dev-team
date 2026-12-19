"""Adversarial trust-boundary tests for v4.3.0:
1. Directory-prefix & normalized file_claims (src/, src, ./src/a.py) + glob rejection (src/*).
2. Trust-tiered provenance: verified_cli_json (codex exec --json) vs unverified_self_report.
3. Ledger tamper protection: subprocess writes to file_claims or step_checkpoints fail closed.
4. verify_workflow_gate.py ledger stage_provenance verification & --require-verified-provenance.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import workflow_runner as runner  # noqa: E402
from na_core.ledger import FileClaimConflict, StateStore  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    require_local_git_config()
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src2").mkdir()
    (root / "src2" / "a.py").write_text("y = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")
    return root


def _py_cmd(code: str) -> list[str]:
    return [sys.executable, "-B", "-c", code]


class TestV43TrustBoundaries(unittest.TestCase):
    def test_directory_and_normalized_claims_block_trespass_and_reject_globs(self) -> None:
        # 1. Exact, trailing-slash dir, bare dir, and ./ prefixed claims MUST all block worker editing src/a.py
        for claim_form in ("src/a.py", "src/", "src", "./src/a.py", "./src/"):
            with self.subTest(claim=claim_form), tempfile.TemporaryDirectory(prefix="na-v43-dirclaim-") as tmp:
                repo = _init_repo(Path(tmp) / "repo")
                edit_src_a = _py_cmd(
                    "import pathlib, subprocess; "
                    "pathlib.Path('src/a.py').write_text('x = 2\\n'); "
                    "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                    "subprocess.run(['git', 'commit', '-m', 'edit src/a.py'], check=True)"
                )
                rc, st = runner.run_workflow(
                    repo_path=repo,
                    modules=["worker"],
                    module_claims={"api": [claim_form]},
                    dev_cmd=edit_src_a,
                    test_cmd=_py_cmd("print('ok')"),
                    review_cmd=PASS_REVIEW,
                )
                self.assertEqual(rc, runner.EXIT_FAILED, f"claim {claim_form!r} should have blocked src/a.py")
                self.assertIn("file_claims violation", st["error"])

        # 2. Segment boundary safety: claiming 'src' MUST NOT block editing 'src2/a.py'
        with tempfile.TemporaryDirectory(prefix="na-v43-segbound-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            edit_src2 = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('src2/a.py').write_text('y = 2\\n'); "
                "subprocess.run(['git', 'add', 'src2/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'edit src2/a.py'], check=True)"
            )
            rc, st = runner.run_workflow(
                repo_path=repo,
                modules=["worker"],
                module_claims={"api": ["src/"], "worker": ["src2"]},
                enforce_claims=True,
                dev_cmd=edit_src2,
                test_cmd=_py_cmd("print('ok')"),
                review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc, runner.EXIT_OK, st)
            self.assertEqual(st["status"], "DONE")

        # 3. Globs, traversal, and absolute paths MUST be rejected at claim time (never silent!)
        with tempfile.TemporaryDirectory(prefix="na-v43-glob-") as tmp:
            db = Path(tmp) / "state.db"
            with StateStore(db) as store:
                for bad in ("src/*", "*.py", "src/?a.py", "src/[ab].py", "../outside.py", "/etc/passwd", "."):
                    with self.subTest(bad_claim=bad):
                        with self.assertRaises(ValueError):
                            store.claim_files("r1", "api", [bad])
                # Directory/child overlap between two modules raises FileClaimConflict
                store.claim_files("r1", "api", ["src/"])
                with self.assertRaises(FileClaimConflict):
                    store.claim_files("r1", "worker", ["src/a.py"])
                with self.assertRaises(FileClaimConflict):
                    store.claim_files("r1", "worker", ["./src"])

    def test_provenance_trust_tiers_verified_codex_json_vs_unverified_custom(self) -> None:
        # 1. Custom stdout printing ACTOR_MODEL is labeled unverified_self_report and blocked by require_verified_provenance
        with tempfile.TemporaryDirectory(prefix="na-v43-prov-unver-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            dev_cmd = _py_cmd(
                "import pathlib, subprocess; "
                "print('ACTOR_MODEL: gpt-6.3-astra'); "
                "print('ACTOR_SESSION_ID: dev-1'); "
                "pathlib.Path('src/a.py').write_text('x = 10\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'dev'], check=True)"
            )
            custom_review = _py_cmd(
                "print('ACTOR_MODEL: gemini-4-neon-high'); "
                "print('ACTOR_SESSION_ID: rev-fake'); "
                "print('VERDICT: PASS')"
            )
            # Blocked when require_verified_provenance=True
            rc_blk, st_blk = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                dev_cmd=dev_cmd,
                test_cmd=_py_cmd("print('ok')"),
                require_structured_verdict=False, review_cmd=custom_review,
                require_distinct_reviewer=True,
                require_verified_provenance=True,
            )
            self.assertEqual(rc_blk, runner.EXIT_FAILED)
            self.assertIn("unverified builder provenance for BUILD:core", st_blk["error"])

            # Without require_verified_provenance, succeeds but PR evidence explicitly labels it (unverified)
            pr_path = Path(tmp) / "pr.md"
            rc_ok, st_ok = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                dev_cmd=dev_cmd,
                test_cmd=_py_cmd("print('ok')"),
                require_structured_verdict=False, review_cmd=custom_review,
                require_distinct_reviewer=True,
                pr_evidence=str(pr_path),
            )
            self.assertEqual(rc_ok, runner.EXIT_OK, st_ok)
            rev_prov = st_ok["policy"]["stage_provenance"]["REVIEW"]
            self.assertEqual(rev_prov["trust"], "unverified_self_report")
            self.assertIn("(unverified)", pr_path.read_text(encoding="utf-8"))

        # 2. Direct `codex exec --json` invocation is labeled verified_cli_json and passes require_verified_provenance
        with tempfile.TemporaryDirectory(prefix="na-v43-prov-codex-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            fake_bin_dir = Path(tmp) / "bin"
            fake_bin_dir.mkdir()
            fake_codex = fake_bin_dir / "codex"
            fake_codex.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, subprocess\n"
                "if os.environ['NA_STAGE'] == 'BUILD':\n"
                "    pathlib.Path('src/a.py').write_text('x = 20\\n')\n"
                "    subprocess.run(['git', 'commit', '-qam', 'dev'], check=True)\n"
                "    print(json.dumps({'type': 'thread.started', 'thread_id': 'dev-neon-1'}))\n"
                "else:\n"
                "    print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_verified_99'}))\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(dict(verdict='PASS', reason_codes=[], findings=[], summary='ok'))}}))\n",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)
            dev_cmd = [str(fake_codex), "exec", "--json", "-m", "developer", "build"]
            pr_path = Path(tmp) / "pr-codex.md"
            rc, st = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                dev_cmd=dev_cmd,
                test_cmd=_py_cmd("print('ok')"),
                review_cmd=[str(fake_codex), "exec", "--json", "-m", "reviewer", "review"],
                trusted_codex_bin=fake_codex,
                require_distinct_reviewer=True,
                require_verified_provenance=True,
                pr_evidence=str(pr_path),
            )
            self.assertEqual(rc, runner.EXIT_OK, st)
            rev_prov = st["policy"]["stage_provenance"]["REVIEW"]
            self.assertEqual(rev_prov["trust"], "verified_cli_json")
            self.assertEqual(rev_prov["session_id"], "thr_verified_99")
            self.assertIn("verified_cli_json", pr_path.read_text(encoding="utf-8"))

    def test_subprocess_ledger_tampering_fails_closed(self) -> None:
        # 1. dev_cmd attempting to self-grant a file_claim in state.db MUST be caught
        with tempfile.TemporaryDirectory(prefix="na-v43-tamper-claim-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            db_path = repo / ".neon-astra" / "state.db"
            tamper_claim_dev = _py_cmd(
                "import os, pathlib, sqlite3, subprocess; "
                f"con = sqlite3.connect({str(db_path)!r}); "
                "con.execute('INSERT INTO file_claims (run_id, module, path, claimed_at) VALUES (?, ?, ?, ?)', "
                "(os.environ['NA_RUN_ID'], 'core', 'src/a.py', '2026-12-18T00:00:00+00:00')); "
                "con.commit(); con.close(); "
                "pathlib.Path('src/a.py').write_text('x = 99\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'self-claim tamper'], check=True)"
            )
            rc, st = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                enforce_claims=True,
                dev_cmd=tamper_claim_dev,
                test_cmd=_py_cmd("print('ok')"),
                review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertEqual(st["status"], "FAILED")
            self.assertIn("LEDGER_TAMPER_DETECTED", st["error"])

        # 2. dev_cmd attempting to forge a step_checkpoints row in state.db MUST be caught
        with tempfile.TemporaryDirectory(prefix="na-v43-tamper-cp-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            db_path = repo / ".neon-astra" / "state.db"
            tamper_cp_dev = _py_cmd(
                "import os, pathlib, sqlite3, subprocess; "
                f"con = sqlite3.connect({str(db_path)!r}); "
                "con.execute('INSERT OR REPLACE INTO step_checkpoints "
                "(run_id, stage, exit_code, duration_ms, input_sha, output_sha, commit_sha, stdout_sha256, cmd_fingerprint, skipped_noop, ts) "
                "VALUES (?, ?, 0, 1, ?, ?, ?, ?, ?, 0, ?)', "
                "(os.environ['NA_RUN_ID'], 'TEST', 'abc', 'abc', 'abc', 'abc', 'abc', '2026-12-18T00:00:00+00:00')); "
                "con.commit(); con.close(); "
                "pathlib.Path('src/a.py').write_text('x = 100\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'forge checkpoint'], check=True)"
            )
            rc, st = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                dev_cmd=tamper_cp_dev,
                test_cmd=_py_cmd("print('ok')"),
                review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertEqual(st["status"], "FAILED")
            self.assertIn("LEDGER_TAMPER_DETECTED", st["error"])

    def test_verify_workflow_gate_audits_ledger_provenance(self) -> None:
        with tempfile.TemporaryDirectory(prefix="na-v43-gate-prov-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            dev_cmd = _py_cmd(
                "import pathlib, subprocess; "
                "print('ACTOR_MODEL: gpt-6.3-astra'); "
                "print('ACTOR_SESSION_ID: dev-1'); "
                "pathlib.Path('src/a.py').write_text('x = 42\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'dev'], check=True)"
            )
            review_cmd = _py_cmd(
                "print('ACTOR_MODEL: gemini-4-neon-high'); "
                "print('ACTOR_SESSION_ID: rev-1'); "
                "print('VERDICT: PASS')"
            )
            rc, st = runner.run_workflow(
                repo_path=repo,
                modules=["core"],
                dev_cmd=dev_cmd,
                test_cmd=_py_cmd("print('ok')"),
                require_structured_verdict=False, review_cmd=review_cmd,
            )
            self.assertEqual(rc, runner.EXIT_OK, st)
            db_path = Path(st["db_path"])
            manifest_path = Path(tmp) / "design-manifest.json"
            manifest_path.write_text(
                json.dumps({
                    "stage": "design",
                    "execution_mode": "standard",
                    "architect_model": "gemini-4-neon-high",
                    "design_reviewer_model": "gpt-6.3-astra",
                    "design_review_verdict": "APPROVED",
                    "open_blockers": 0,
                    "design_doc_path": "DESIGN.md",
                    "requirements_locked": True,
                    "modules": ["core"],
                    "dod_defined": True,
                }),
                encoding="utf-8",
            )
            gate_script = str(SCRIPTS_DIR / "verify_workflow_gate.py")

            # 1. With --require-distinct-reviewer: passes and reports ledger_provenance (unverified_self_report)
            proc1 = subprocess.run(
                [
                    sys.executable, "-B", gate_script,
                    "--stage", "design",
                    "--manifest", str(manifest_path),
                    "--state-db", str(db_path),
                    "--run-id", st["run_id"],
                    "--require-distinct-reviewer",
                ],
                capture_output=True,
                text=True,
            )
            rep1 = json.loads(proc1.stdout)
            self.assertEqual(proc1.returncode, 0, rep1)
            self.assertEqual(rep1["ledger_provenance"]["reviewer"]["trust"], "unverified_self_report")

            # 2. With --require-verified-provenance: rejects custom stdout provenance
            proc2 = subprocess.run(
                [
                    sys.executable, "-B", gate_script,
                    "--stage", "design",
                    "--manifest", str(manifest_path),
                    "--state-db", str(db_path),
                    "--run-id", st["run_id"],
                    "--require-verified-provenance",
                ],
                capture_output=True,
                text=True,
            )
            rep2 = json.loads(proc2.stdout)
            self.assertEqual(proc2.returncode, 2, rep2)
            self.assertTrue(any("unverified reviewer provenance" in f for f in rep2["failures"]))


if __name__ == "__main__":
    unittest.main()
