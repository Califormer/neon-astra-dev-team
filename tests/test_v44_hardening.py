"""Adversarial hardening tests for v4.4.0:
1. Full ledger tamper seal covering all `runs` columns + hash-chained `audit_events`
   + post-run `verify_workflow_gate.py` chain check + legitimate human handoff + external `--db`.
2. Hardened provenance: real `codex exec --json` v0.177.4 event whitelist, `-m`/`config.toml` model
   resolution, `/tmp` & repo binary spoof blocking, `--trusted-codex-bin`/`--trusted-codex-sha256`
   allowlist, `binary_path`/`binary_sha256` persistence, and `BUILD:*` + `REVIEW` enforcement.
3. Hardened `file_claims`: `.git` rejection and `core.ignorecase=true` case-folded blocking.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import require_local_git_config, setUpModule
else:
    from test_helpers import require_local_git_config, setUpModule
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import verify_workflow_gate as gate
import workflow_runner as wr
from na_core import guards
from na_core.ledger import StateStore


def _init_repo(root: Path) -> Path:
    require_local_git_config()
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _make_fake_codex(path: Path, *, thread_id: str, verdict: str | None = None, touch_file: str | None = None) -> str:
    body = [
        "#!/usr/bin/env python3",
        "import json, subprocess, sys",
        "from pathlib import Path",
        f"print(json.dumps({{'type': 'thread.started', 'thread_id': {thread_id!r}}}))",
        "print(json.dumps({'type': 'turn.started'}))",
    ]
    if touch_file:
        body += [
            f"p = Path({touch_file!r})",
            "p.parent.mkdir(parents=True, exist_ok=True)",
            "p.write_text('updated = True\\n', encoding='utf-8')",
            f"subprocess.run(['git', 'add', {touch_file!r}], check=True)",
            "subprocess.run(['git', 'commit', '-m', 'codex dev change'], check=True, capture_output=True)",
        ]
    if verdict:
        body += [
            f"print(json.dumps({{'type': 'item.completed', 'item': {{'type': 'agent_message', 'text': {verdict!r}}}}}))",
        ]
    body.append("print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))")
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestV44Hardening(unittest.TestCase):
    def test_full_ledger_tamper_seal_catches_runs_and_audit_mutations(self) -> None:
        """Mutating runs columns or deleting/editing audit_events during a child stage triggers LEDGER_TAMPER_DETECTED."""
        tamper_sqls = [
            "UPDATE runs SET tokens_used = 999",
            "UPDATE runs SET cost_usd = 9.99",
            "UPDATE runs SET limits_json = '{\"max_wall_seconds\":99999,\"step_timeout_seconds\":99999,\"max_tokens\":999999999,\"max_cost_usd\":99999.0,\"max_iterations\":0}'",
            "UPDATE runs SET error = 'forged'",
            "UPDATE runs SET status = 'DONE'",
            "DELETE FROM audit_events",
            "UPDATE audit_events SET event = 'FORGED' WHERE id = (SELECT MAX(id) FROM audit_events)",
        ]
        for idx, sql in enumerate(tamper_sqls):
            with self.subTest(case=idx, sql=sql):
                with tempfile.TemporaryDirectory(prefix=f"na-v44-tamper-{idx}-") as td:
                    root = Path(td)
                    repo = _init_repo(root)
                    db = root / "external_state.db"
                    tamper_script = (
                        "import pathlib, sqlite3, subprocess; "
                        f"conn = sqlite3.connect({str(db)!r}); "
                        f"conn.execute({sql!r}); conn.commit(); conn.close(); "
                        "pathlib.Path('src/a.py').write_text('x = 2\\n'); "
                        "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                        "subprocess.run(['git', 'commit', '-m', 'dev'], check=True)"
                    )
                    rc, st = wr.run_workflow(
                        repo,
                        modules=["api"],
                        db_path=db,
                        dev_cmd=[sys.executable, "-c", tamper_script],
                        test_cmd=[sys.executable, "-c", "print('ok')"],
                        review_cmd=[sys.executable, "-c", "print('PASS')"],
                    )
                    self.assertNotEqual(rc, 0, f"Tamper SQL should have failed closed: {sql}")
                    self.assertIn("LEDGER_TAMPER_DETECTED", str(st.get("error", "")))

    def test_verify_workflow_gate_catches_post_run_audit_chain_tampering_and_external_db(self) -> None:
        """External --db works end-to-end, and post-run deletion/editing of audit_events fails verify_workflow_gate."""
        with tempfile.TemporaryDirectory(prefix="na-v44-chain-") as td:
            root = Path(td)
            repo = _init_repo(root)
            ext_db = root / "outside-ledger" / "state.db"
            dev_py = (
                "import pathlib, subprocess; "
                "pathlib.Path('src/a.py').write_text('x = 2\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'dev'], check=True)"
            )
            rc, st = wr.run_workflow(
                repo,
                modules=["api"],
                db_path=ext_db,
                dev_cmd=[sys.executable, "-c", dev_py],
                test_cmd=[sys.executable, "-c", "print('ok')"],
                review_cmd=[sys.executable, "-c", "print('PASS')"],
            )
            self.assertEqual(rc, 0, st)
            self.assertEqual(st["status"], "DONE")
            run_id = st["run_id"]
            cand_sha = st["candidate_sha"]

            with StateStore(ext_db, read_only=True) as store:
                self.assertTrue(store.verify_audit_chain(run_id))

            notes = repo / "RELEASE_NOTES.md"
            notes.write_text("# v4.4.0\n", encoding="utf-8")
            manifest = {
                "stage": "release",
                "state_db": str(ext_db),
                "run_id": run_id,
                "candidate_sha": cand_sha,
                "developer_model": "gpt-6.3-astra",
                "round1_acceptor_model": "gemini-4-neon",
                "round2_reviewer_model": "claude-opus-5.5",
                "round1_verdict": "PASS",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 0,
                "release_tag": "v4.4.0",
                "release_notes_path": "RELEASE_NOTES.md",
                "user_approved_release": True,
            }
            failures_clean = gate.validate_release(dict(manifest), repo_root=repo)
            self.assertEqual(failures_clean, [])

            # Post-run tamper: delete the last audit_events row
            conn = sqlite3.connect(str(ext_db))
            conn.execute("DELETE FROM audit_events WHERE id = (SELECT MAX(id) FROM audit_events WHERE run_id=?)", (run_id,))
            conn.commit()
            conn.close()

            with StateStore(ext_db, read_only=True) as store:
                self.assertFalse(store.verify_audit_chain(run_id))

            failures_tampered = gate.validate_release(dict(manifest), repo_root=repo)
            self.assertTrue(
                any("LEDGER_TAMPER_DETECTED" in f for f in failures_tampered),
                f"Expected LEDGER_TAMPER_DETECTED, got: {failures_tampered}",
            )

    def test_legitimate_handoff_preserves_seal_and_chain(self) -> None:
        """Human pause -> resume handoff updates status and audit chain without tripping the tamper seal."""
        with tempfile.TemporaryDirectory(prefix="na-v44-handoff-") as td:
            root = Path(td)
            repo = _init_repo(root)
            db = root / "state.db"
            dev_py = (
                "import pathlib, subprocess; "
                "pathlib.Path('src/a.py').write_text('x = 2\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'dev'], check=True)"
            )
            pause_test = (
                f"import sys; sys.path.insert(0, {str(SCRIPTS_DIR)!r}); "
                "from pathlib import Path; from na_core.ledger import StateStore; "
                f"s = StateStore(Path({str(db)!r})); "
                "rid = s.conn.execute('SELECT run_id FROM runs').fetchone()[0]; "
                "s.handoff(rid, 'pause', reason='human check'); s.close()"
            )
            rc, st = wr.run_workflow(
                repo,
                modules=["api"],
                db_path=db,
                dev_cmd=[sys.executable, "-c", dev_py],
                test_cmd=[sys.executable, "-c", pause_test],
                review_cmd=[sys.executable, "-c", "print('PASS')"],
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(st["status"], "PAUSED")
            run_id = st["run_id"]

            with StateStore(db) as store:
                self.assertTrue(store.verify_audit_chain(run_id))
                store.handoff(run_id, "resume", reason="continue")
                self.assertTrue(store.verify_audit_chain(run_id))

            rc2, st2 = wr.run_workflow(
                repo,
                resume_run_id=run_id,
                db_path=db,
                dev_cmd=[sys.executable, "-c", dev_py],
                test_cmd=[sys.executable, "-c", "print('ok')"],
                review_cmd=[sys.executable, "-c", "print('PASS')"],
            )
            self.assertEqual(rc2, 0, st2)
            self.assertEqual(st2["status"], "DONE")
            with StateStore(db, read_only=True) as store:
                self.assertTrue(store.verify_audit_chain(run_id))

    def test_provenance_blocks_tmp_spoof_allows_pinned_codex_and_enforces_builders(self) -> None:
        """Spoofed /tmp codex cannot earn verified_cli_json; pinned binary with real v0.177.4 JSONL + -m/config works; BUILD:* is enforced."""
        with tempfile.TemporaryDirectory(prefix="na-v44-prov-") as td:
            root = Path(td)
            repo = _init_repo(root)
            # 1. Spoofed /tmp/codex binary
            fake_dir = root / "spoof"
            fake_dir.mkdir()
            fake_dev_codex = fake_dir / "codex"
            dev_sha = _make_fake_codex(fake_dev_codex, thread_id="019d-dev-thread", touch_file="src/a.py")

            # Without --trusted-codex-bin, /tmp binary is untrusted
            inv = guards.resolve_codex_invocation(
                [str(fake_dev_codex), "exec", "--json", "-m", "gpt-6.3-astra", "build"],
                cwd=repo,
                repo=repo,
            )
            self.assertIsNotNone(inv)
            assert inv is not None
            self.assertFalse(inv.trusted)
            self.assertEqual(inv.binary_sha256, dev_sha)
            self.assertEqual(inv.model, "gpt-6.3-astra")

            # Non-whitelisted JSON lines are ignored
            prov_fake_json = guards.extract_actor_provenance(
                '{"model":"forged-model","thread_id":"forged-id"}\n'
                '{"type":"item.completed","model":"forged-2","thread_id":"forged-2"}\n',
                invocation=inv,
            )
            self.assertIsNone(prov_fake_json["session_id"])
            self.assertEqual(prov_fake_json["trust"], "none")

            # Real v0.177.4 JSONL without model field falls back to CODEX_HOME/config.toml when -m is absent
            codex_home = root / "codex_home"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text('model = "gpt-6.3-astra-from-config"\n', encoding="utf-8")
            old_home = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(codex_home)
            try:
                inv_pinned = guards.resolve_codex_invocation(
                    [str(fake_dev_codex), "exec", "--json", "build"],
                    cwd=repo,
                    repo=repo,
                    trusted_codex_bin=fake_dev_codex,
                    trusted_codex_sha256=dev_sha,
                )
            finally:
                if old_home is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = old_home
            self.assertIsNotNone(inv_pinned)
            assert inv_pinned is not None
            self.assertTrue(inv_pinned.trusted)
            self.assertEqual(inv_pinned.model, "gpt-6.3-astra-from-config")

            # 2. E2E: --require-verified-provenance rejects unverified /tmp codex
            rc_spoof, st_spoof = wr.run_workflow(
                repo,
                modules=["api"],
                db_path=root / "db_spoof.db",
                dev_cmd=[str(fake_dev_codex), "exec", "--json", "-m", "gpt-6.3-astra", "build"],
                test_cmd=[sys.executable, "-c", "print('ok')"],
                review_cmd=[str(fake_dev_codex), "exec", "--json", "-m", "gemini-4-neon", "review"],
                require_verified_provenance=True,
            )
            self.assertNotEqual(rc_spoof, 0)
            self.assertIn("unverified builder provenance", str(st_spoof.get("error", "")))

            # 3. E2E: Single pinned codex binary acting as both dev (with distinct thread) and review (distinct thread)
            combo_codex = root / "trusted_dir" / "codex"
            combo_codex.parent.mkdir()
            combo_script = """#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path
mode = sys.argv[-1]
if mode == "build":
    print(json.dumps({"type": "thread.started", "thread_id": "019d-build-session"}))
    Path("src/a.py").write_text("x = 42\\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/a.py"], check=True)
    subprocess.run(["git", "commit", "-m", "trusted build"], check=True, capture_output=True)
else:
    print(json.dumps({"type": "thread.started", "thread_id": "019d-review-session"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 4}}))
"""
            combo_codex.write_text(combo_script, encoding="utf-8")
            combo_codex.chmod(combo_codex.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            combo_sha = hashlib.sha256(combo_codex.read_bytes()).hexdigest()

            db_ok = root / "db_ok.db"
            rc_ok, st_ok = wr.run_workflow(
                repo,
                modules=["api"],
                db_path=db_ok,
                dev_cmd=[str(combo_codex), "exec", "--json", "-m", "gpt-6.3-astra", "build"],
                test_cmd=[sys.executable, "-c", "print('ok')"],
                review_cmd=[str(combo_codex), "exec", "--json", "-m", "gpt-6.3-astra", "review"],
                require_verified_provenance=True,
                trusted_codex_bin=combo_codex,
                trusted_codex_sha256=combo_sha,
            )
            self.assertEqual(rc_ok, 0, st_ok)
            self.assertEqual(st_ok["status"], "DONE")
            prov = st_ok["policy"]["stage_provenance"]
            self.assertEqual(prov["BUILD:api"]["trust"], "verified_cli_json")
            self.assertEqual(prov["BUILD:api"]["binary_sha256"], combo_sha)
            self.assertEqual(prov["BUILD:api"]["binary_path"], str(combo_codex.resolve()))
            self.assertEqual(prov["REVIEW"]["trust"], "verified_cli_json")
            self.assertEqual(prov["REVIEW"]["session_id"], "019d-review-session")

            # Verify gate surfaces binary_path / binary_sha256 and passes with --require-verified-provenance
            notes = repo / "RELEASE_NOTES.md"
            notes.write_text("# v4.4.0\n", encoding="utf-8")
            gate_data = {
                "stage": "release",
                "state_db": str(db_ok),
                "run_id": st_ok["run_id"],
                "candidate_sha": st_ok["candidate_sha"],
                "require_verified_provenance": True,
                "developer_model": "gpt-6.3-astra",
                "round1_acceptor_model": "gemini-4-neon",
                "round2_reviewer_model": "claude-opus-5.5",
                "round1_verdict": "PASS",
                "round2_verdict": "PASS",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "deploy_check_exit_code": 0,
                "unresolved_blockers": 0,
                "fix_rounds_used": 0,
                "release_tag": "v4.4.0",
                "release_notes_path": "RELEASE_NOTES.md",
                "user_approved_release": True,
            }
            self.assertEqual(gate.validate_release(gate_data, repo_root=repo), [])
            self.assertEqual(gate_data["_ledger_provenance"]["builders"]["BUILD:api"]["binary_sha256"], combo_sha)
            self.assertEqual(gate_data["_ledger_provenance"]["reviewer"]["binary_path"], str(combo_codex.resolve()))

    def test_file_claims_reject_git_dir_and_respect_core_ignorecase(self) -> None:
        """normalize_claim_path rejects .git paths; core.ignorecase=true makes SRC block src/a.py."""
        for bad in (".git", ".git/config", ".GIT", "sub/.git/hooks", "./.git/HEAD"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                guards.normalize_claim_path(bad)

        self.assertTrue(guards.claims_overlap("SRC", "src/a.py", case_insensitive=True))
        self.assertFalse(guards.claims_overlap("SRC", "src/a.py", case_insensitive=False))
        self.assertTrue(guards.path_matches_claim("src/a.py", "SRC", case_insensitive=True))

        with tempfile.TemporaryDirectory(prefix="na-v44-ignorecase-") as td:
            root = Path(td)
            repo = _init_repo(root)
            subprocess.run(["git", "config", "core.ignorecase", "true"], cwd=repo, check=True, capture_output=True)
            self.assertTrue(guards.repo_ignorecase(repo))
            dev_py = (
                "import pathlib, subprocess; "
                "pathlib.Path('src/a.py').write_text('x = 99\\n'); "
                "subprocess.run(['git', 'add', 'src/a.py'], check=True); "
                "subprocess.run(['git', 'commit', '-m', 'trespass'], check=True)"
            )
            rc, st = wr.run_workflow(
                repo,
                modules=["worker"],
                db_path=root / "ic.db",
                module_claims={"api": ["SRC"]},
                dev_cmd=[sys.executable, "-c", dev_py],
                test_cmd=[sys.executable, "-c", "print('ok')"],
                review_cmd=[sys.executable, "-c", "print('PASS')"],
            )
            self.assertNotEqual(rc, 0)
            self.assertIn("file_claims violation", str(st.get("error", "")))


if __name__ == "__main__":
    unittest.main()
