#!/usr/bin/env python3
"""End-to-end acceptance tests for workflow_runner.py (v3.17 SQLite WAL + CAS + Codex adapter)."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import decimal
import signal
import time
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from typing import Any
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
import workflow_runner  # noqa: E402


class TestWorkflowRunner(unittest.TestCase):
    def test_live_git_sqlite_wal_acceptance_suite(self):
        require_local_git_config()
        report = workflow_runner.run_self_test()
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["total"], 24)

    def test_v315_verdict_and_usage_regressions(self):
        # P0-01: explicit negative verdicts must reject even after PASS
        for payload in (
            "PASS\nFinal verdict is BLOCKED",
            "Verdict: PASS\nFinal decision: \u274c REJECTED",
            'PASS\n{"review":"FAIL"}',
        ):
            ok, reason = workflow_runner._evaluate_review_verdict(payload, "")
            self.assertFalse(ok, msg=f"should reject: {payload!r} (got {reason})")

        # P0-02: Codex JSONL intermediate agent_message cannot approve if final agent_message does not
        codex_stream = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Test result: PASS"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Review incomplete. More evidence needed."}}),
        ])
        ok2, reason2 = workflow_runner._evaluate_review_verdict(codex_stream, "")
        self.assertFalse(ok2, msg=f"intermediate agent_message should not approve: {reason2}")

        codex_ok = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Checking files..."}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "VERDICT: PASS"}}),
        ])
        ok3, reason3 = workflow_runner._evaluate_review_verdict(codex_ok, "")
        self.assertTrue(ok3, msg=f"final agent_message PASS should approve: {reason3}")

        # P0-04: Sibling dict keys sum independently; mirrored container+envelope deduplicates
        acc_sib = {"tokens": 0, "cost_usd": workflow_runner.decimal.Decimal(0)}
        workflow_runner._inspect_text_stream(
            json.dumps({"calls": {"one": {"tokens": 4, "cost_usd": 3}, "two": {"tokens": 4, "cost_usd": 3}}}),
            acc_sib,
            parse_usage=True,
        )
        self.assertEqual(acc_sib["tokens"], 8)
        self.assertEqual(float(acc_sib["cost_usd"]), 6.0)

        acc_mir = {"tokens": 0, "cost_usd": workflow_runner.decimal.Decimal(0)}
        workflow_runner._inspect_text_stream(
            json.dumps({"usage": {"tokens": 10, "cost_usd": 0.5}, "result": {"usage": {"tokens": 10, "cost_usd": 0.5}}}),
            acc_mir,
            parse_usage=True,
        )
        self.assertEqual(acc_mir["tokens"], 10)
        self.assertEqual(float(acc_mir["cost_usd"]), 0.5)

    def test_v315_db_journal_symlink_and_ledger_corruption_regressions(self):
        require_local_git_config()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            # P0-16: cyclic symlink returns EXIT_USAGE without uncaught RuntimeError
            loop = base / "loop"
            os.symlink("loop", loop)
            rc_loop = workflow_runner.main(["--repo", str(loop), "--inspect"])
            self.assertEqual(rc_loop, workflow_runner.EXIT_USAGE)

            # P0-12: tracked custom.db-journal must NOT be deleted when opening --db
            repo = base / "repo_j"
            workflow_runner._init_temp_git_repo(repo)
            jfile = repo / "custom.db-journal"
            jfile.write_text("tracked-journal-data\n", encoding="utf-8")
            subprocess.run(["git", "add", "custom.db-journal"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "commit", "-m", "track journal"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
            rc_j, st_j = workflow_runner.run_workflow(
                repo, modules=["m1"], dev_cmd="true", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW, db_path=repo / "custom.db"
            )
            self.assertEqual(rc_j, workflow_runner.EXIT_USAGE, msg=st_j)
            self.assertTrue(jfile.is_file(), "tracked custom.db-journal must remain untouched")

            # P0-15 + P1-07 + P1-08 + P1-09: closed DB inspect creates no -wal/-shm & rejects corrupted ledger
            repo2 = base / "repo_insp"
            workflow_runner._init_temp_git_repo(repo2)
            dev_cmd = [sys.executable, "-c", "from pathlib import Path; import subprocess; Path('f.txt').write_text('1\\n'); subprocess.run(['git','add','.'], check=True); subprocess.run(['git','commit','-m','c'], check=True)"]
            rc_ok, st_ok = workflow_runner.run_workflow(repo2, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_ok, workflow_runner.EXIT_OK, msg=st_ok)
            db2 = repo2 / ".neon-astra" / "state.db"
            self.assertFalse(Path(f"{db2}-wal").exists())
            with workflow_runner.StateStore(db2, read_only=True) as ro:
                snap = ro.inspect_run(st_ok["run_id"])
                self.assertIsNotNone(snap)
                self.assertIn("audit_events_total", snap)
                self.assertIn("audit_events_truncated", snap)
            self.assertFalse(Path(f"{db2}-wal").exists(), "read-only inspect on closed DB must not create -wal")

            # Corrupt limits_json with 1e309 and resumed_count overflow
            conn = sqlite3.connect(str(db2))
            conn.execute("UPDATE runs SET limits_json = ? WHERE run_id = ?", ('{"max_cost_usd":1e309}', st_ok["run_id"]))
            conn.commit()
            conn.close()
            rc_bad = workflow_runner.main(["--repo", str(repo2), "--inspect", st_ok["run_id"]])
            self.assertEqual(rc_bad, workflow_runner.EXIT_FAILED)

    def test_v315_design_pin_and_locked_design_md_enforcement(self):
        require_local_git_config()
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo_dm"
            workflow_runner._init_temp_git_repo(repo)
            design_cmd = [
                sys.executable, "-c",
                "from pathlib import Path; import subprocess; "
                "Path('DESIGN.md').write_text('# Locked Spec\\n'); "
                "subprocess.run(['git','add','DESIGN.md'], check=True); "
                "subprocess.run(['git','commit','-m','design'], check=True)",
            ]
            # Dev command illegally modifies locked DESIGN.md
            bad_dev = [
                sys.executable, "-c",
                "from pathlib import Path; import subprocess; "
                "Path('DESIGN.md').write_text('# Tampered\\n'); "
                "Path('app.py').write_text('x=1\\n'); "
                "subprocess.run(['git','add','.'], check=True); "
                "subprocess.run(['git','commit','-m','tamper'], check=True)",
            ]
            rc, st = workflow_runner.run_workflow(
                repo, modules=["m1"], design_cmd=design_cmd, dev_cmd=bad_dev, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW
            )
            self.assertEqual(rc, workflow_runner.EXIT_FAILED, msg=st)
            self.assertIn("DESIGN.md", st.get("error", ""))


    def test_v316_streaming_verdicts_usage_and_precision(self) -> None:
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            workflow_runner._init_temp_git_repo(repo)
            dev_ok = "echo ok >> src/app.py && git add src/app.py && git commit -m ok"

            # P0-01: Live Codex JSONL agent_message verdict must propagate through streaming drain
            codex_pass = [
                sys.executable,
                "-c",
                'import json; print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"Verdict: PASS"}}))',
            ]
            rc, st = workflow_runner.run_workflow(repo, dev_cmd=dev_ok, test_cmd="git diff --exit-code", review_cmd=codex_pass, require_structured_verdict=False)
            self.assertEqual(rc, workflow_runner.EXIT_OK, msg=st)
            self.assertEqual(st["status"], "DONE")

            # P0-02: Explicit negative verdicts beat earlier PASS
            for idx_n, neg_cmd in enumerate([
                [sys.executable, "-c", 'print("PASS\\nR2: BLOCKED")'],
                [sys.executable, "-c", 'print("PASS"); print(\'{"gate":"BLOCKED"}\')'],
                [sys.executable, "-c", 'print("PASS"); print(\'{"final_verdict":"FAIL"}\')'],
                [sys.executable, "-c", 'print("PASS\\nFinal verdict: NOT APPROVED")'],
            ]):
                r2 = Path(tmp) / f"neg_{idx_n}"
                workflow_runner._init_temp_git_repo(r2)
                rc_n, st_n = workflow_runner.run_workflow(r2, dev_cmd=dev_ok, test_cmd="git diff --exit-code", review_cmd=neg_cmd)
                self.assertEqual(rc_n, workflow_runner.EXIT_FAILED, msg=(neg_cmd, st_n))
                self.assertEqual(st_n["status"], "FAILED")

            # P0-03: Generic subordinate "Test status: PASS" must not approve review
            r3 = Path(tmp) / "sub_status"
            workflow_runner._init_temp_git_repo(r3)
            rc_s, st_s = workflow_runner.run_workflow(
                r3,
                dev_cmd=dev_ok,
                test_cmd="git diff --exit-code", require_structured_verdict=False, review_cmd=[sys.executable, "-c", 'print("Test status: PASS\\nReview incomplete")'],
            )
            self.assertEqual(rc_s, workflow_runner.EXIT_FAILED, msg=st_s)
            self.assertIn("missing affirmative", st_s["error"])

            # P0-04: Malformed usage record must not abort draining subsequent valid usage records
            r4 = Path(tmp) / "malformed_usage"
            workflow_runner._init_temp_git_repo(r4)
            bad_then_good = [
                sys.executable,
                "-c",
                'print(\'{"tokens":-1}\'); print(\'{"tokens":100}\'); print("Verdict: PASS")',
            ]
            rc_m, st_m = workflow_runner.run_workflow(r4, dev_cmd=dev_ok, test_cmd="git diff --exit-code", review_cmd=bad_then_good, max_tokens=50)
            self.assertEqual(rc_m, workflow_runner.EXIT_CIRCUIT_BREAKER, msg=st_m)
            self.assertEqual(st_m["status"], "TRIPPED_BUDGET")
            self.assertEqual(st_m["usage"]["tokens"], 100)

            # P0-05: 0.1 + 1e-30 must exceed max_cost_usd=0.1 instead of rounding away
            r5 = Path(tmp) / "cost_prec"
            workflow_runner._init_temp_git_repo(r5)
            tiny_cost = [
                sys.executable,
                "-c",
                'print(\'{"cost_usd":0.1}\'); print(\'{"cost_usd":1e-30}\'); print("Verdict: PASS")',
            ]
            rc_c, st_c = workflow_runner.run_workflow(r5, dev_cmd=dev_ok, test_cmd="git diff --exit-code", review_cmd=tiny_cost, max_cost_usd=0.1)
            self.assertEqual(rc_c, workflow_runner.EXIT_CIRCUIT_BREAKER, msg=st_c)
            self.assertEqual(st_c["status"], "TRIPPED_BUDGET")

            # P1-01: Mirrored usage dedup must be order-independent
            acc1: dict = {"tokens": 0, "token_overflow": False, "cost_usd": workflow_runner.decimal.Decimal(0)}
            acc2: dict = {"tokens": 0, "token_overflow": False, "cost_usd": workflow_runner.decimal.Decimal(0)}
            workflow_runner._parse_json_object('{"result":{"usage":{"tokens":50}},"usage":{"tokens":50}}', acc1, parse_usage=True)
            workflow_runner._parse_json_object('{"usage":{"tokens":50},"result":{"usage":{"tokens":50}}}', acc2, parse_usage=True)
            self.assertEqual(acc1["tokens"], 50)
            self.assertEqual(acc2["tokens"], 50)

    def test_v316_db_pathspecs_sidecars_schema_and_ro_inspect(self) -> None:
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            # P0-10 & P0-12: Literal pathspecs for :state.db and :(db).sqlite
            repo = Path(tmp) / "repo_ps"
            workflow_runner._init_temp_git_repo(repo)
            (repo / ":state.db-journal").write_text("tracked\n", encoding="utf-8")
            workflow_runner._git(repo, ["--literal-pathspecs", "add", "--", ":state.db-journal"])
            workflow_runner._git(repo, ["commit", "-m", "track colon journal"])
            rc1, st1 = workflow_runner.run_workflow(
                repo,
                db_path=repo / ":state.db",
                dev_cmd="echo a >> src/app.py && git add . && git commit -m a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc1, workflow_runner.EXIT_USAGE, msg=st1)
            self.assertTrue((repo / ":state.db-journal").exists())

            rc2, st2 = workflow_runner.run_workflow(
                repo,
                db_path=repo / ":(db).sqlite",
                dev_cmd="echo a >> src/app.py && git add . && git commit -m a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc2, workflow_runner.EXIT_OK, msg=st2)

            # P0-11: Pre-existing orphan -journal without DB must be rejected and preserved
            orphan_j = repo / "orphan.db-journal"
            orphan_j.write_text("keep-me\n", encoding="utf-8")
            rc3, st3 = workflow_runner.run_workflow(
                repo,
                db_path=repo / "orphan.db",
                dev_cmd="echo a >> src/app.py && git add . && git commit -m a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc3, workflow_runner.EXIT_USAGE, msg=st3)
            self.assertEqual(orphan_j.read_text(encoding="utf-8"), "keep-me\n")

            # P0-13 & P0-14: Corrupted schema / policy fields / missing required_gates key fail cleanly
            repo_c = Path(tmp) / "repo_corrupt"
            workflow_runner._init_temp_git_repo(repo_c)
            db_c = repo_c / ".neon-astra" / "state.db"
            rc_init, st_init = workflow_runner.run_workflow(
                repo_c,
                db_path=db_c,
                dev_cmd="echo a >> src/app.py && git add . && git commit -m a",
                test_cmd="git diff --exit-code", review_cmd="echo BLOCKED",
                deploy_check_cmd="echo ok",
            )
            self.assertEqual(rc_init, workflow_runner.EXIT_FAILED)
            rid = st_init["run_id"]
            import sqlite3 as _sq
            conn = _sq.connect(str(db_c))
            pol = workflow_runner.json.loads(conn.execute("SELECT policy_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])
            pol["required_gates"].pop("deploy_check", None)
            conn.execute("UPDATE runs SET policy_json=? WHERE run_id=?", (workflow_runner.json.dumps(pol), rid))
            conn.commit()
            conn.close()
            rc_rg, st_rg = workflow_runner.run_workflow(repo_c, db_path=db_c, resume_run_id=rid, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_rg, workflow_runner.EXIT_USAGE, msg=st_rg)

            conn = _sq.connect(str(db_c))
            pol["required_gates"]["deploy_check"] = True
            pol["original_limits"] = 42
            conn.execute("UPDATE runs SET policy_json=?, query=? WHERE run_id=?", (workflow_runner.json.dumps(pol), b"\x00\x01", rid))
            conn.commit()
            conn.close()
            rc_cor, st_cor = workflow_runner.run_workflow(repo_c, db_path=db_c, resume_run_id=rid, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW, deploy_check_cmd="echo ok")
            self.assertEqual(rc_cor, workflow_runner.EXIT_USAGE, msg=st_cor)

            # P1-05: Read-only inspect with -wal present and -shm absent must not create -shm in source dir
            wal_dir = Path(tmp) / "ro_wal"
            wal_dir.mkdir()
            src_db = wal_dir / "state.db"
            import shutil as _sh
            _sh.copyfile(db_c, src_db)
            Path(f"{src_db}-wal").write_bytes(b"")
            shm_f = Path(f"{src_db}-shm")
            if shm_f.exists():
                shm_f.unlink()
            with workflow_runner.StateStore(src_db, read_only=True) as ro_store:
                try:
                    ro_store.inspect_run("latest")
                except RuntimeError:
                    pass
            self.assertFalse(shm_f.exists(), "read-only inspect must not create -shm beside source DB")

    def test_v316_symlink_design_worktree_identity_and_pin_on_fail(self) -> None:
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            # P0-06: Replacing locked DESIGN.md with symlink pointing to old contents must fail
            repo = Path(tmp) / "repo_sym"
            workflow_runner._init_temp_git_repo(repo)
            des_cmd = "printf 'spec-v1' > DESIGN.md && git add DESIGN.md && git commit -m design"
            sym_dev = "rm DESIGN.md && ln -s 'spec-v1' DESIGN.md && git add DESIGN.md && git commit -m symlink_swap"
            rc_sym, st_sym = workflow_runner.run_workflow(repo, design_cmd=des_cmd, dev_cmd=sym_dev, test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_sym, workflow_runner.EXIT_FAILED, msg=st_sym)
            self.assertIn("DESIGN.md", st_sym["error"])

            # P1-02: Failed DESIGN command that committed DESIGN.md must still pin its commit
            repo_p = Path(tmp) / "repo_pin"
            workflow_runner._init_temp_git_repo(repo_p)
            fail_des = "printf 'draft' > DESIGN.md && git add DESIGN.md && git commit -m draft && exit 1"
            rc_p, st_p = workflow_runner.run_workflow(repo_p, design_cmd=fail_des, dev_cmd="echo a", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_p, workflow_runner.EXIT_FAILED)
            pin_ref = f"refs/neon-astra/design/{st_p['run_id']}"
            rc_ref, out_ref, _ = workflow_runner._git(repo_p, ["rev-parse", "--verify", "-q", pin_ref], check=False)
            self.assertEqual(rc_ref, 0, f"expected pinned design ref {pin_ref}")
            self.assertTrue(out_ref.strip())



    def test_v317_ledger_streaming_usage_and_rollback_regressions(self) -> None:
        require_local_git_config()
        from decimal import Decimal
        # P0-08: Unclosed '{' on line 0 must not swallow subsequent valid JSON usage or plain-text verdict
        broken_stream = (
            "{broken opening line\n"
            '{"usage": {"total_tokens": 42, "cost_usd": 0.123456}}\n'
            "VERDICT: REJECT\n"
        )
        acc = {
            "reject": None,
            "approve": None,
            "tokens": 0,
            "cost_usd": Decimal(0),
            "parse_error": None,
        }
        workflow_runner._inspect_text_stream(broken_stream, acc, parse_usage=True)
        self.assertIsNotNone(acc["parse_error"])
        self.assertEqual(acc["tokens"], 42)
        self.assertEqual(str(acc["cost_usd"]), "0.123456")
        self.assertIsNotNone(acc["reject"])

        # P1-01: Mirrored parent+child usage deduplication must be key-order independent
        p1 = '{"total_tokens": 100, "cost_usd": 0.5, "a": {"total_tokens": 100}, "b": {"total_tokens": 100, "cost_usd": 0.5}}'
        p2 = '{"b": {"total_tokens": 100, "cost_usd": 0.5}, "a": {"total_tokens": 100}, "total_tokens": 100, "cost_usd": 0.5}'
        acc1 = {"reject": None, "approve": None, "tokens": 0, "cost_usd": Decimal(0), "parse_error": None}
        acc2 = {"reject": None, "approve": None, "tokens": 0, "cost_usd": Decimal(0), "parse_error": None}
        workflow_runner._inspect_text_stream(p1, acc1, parse_usage=True)
        workflow_runner._inspect_text_stream(p2, acc2, parse_usage=True)
        self.assertEqual(acc1["tokens"], acc2["tokens"])
        self.assertEqual(acc1["cost_usd"], acc2["cost_usd"])
        self.assertEqual(acc1["tokens"], 200)
        self.assertEqual(str(acc1["cost_usd"]), "0.5")

        with tempfile.TemporaryDirectory() as tmp:
            # P0-07: Dropped table on resume must fail closed (EXIT_USAGE), never silently recreate table
            repo_d = Path(tmp) / "repo_drop"
            workflow_runner._init_temp_git_repo(repo_d)
            db_d = repo_d / ".neon-astra" / "state.db"
            rc_d, st_d = workflow_runner.run_workflow(repo_d, db_path=db_d, dev_cmd="echo a > a.txt && git add a.txt && git commit -m a && exit 1", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_d, workflow_runner.EXIT_FAILED)
            conn = sqlite3.connect(str(db_d))
            conn.execute("DROP TABLE audit_events")
            conn.commit()
            conn.close()
            rc_dr, st_dr = workflow_runner.run_workflow(repo_d, db_path=db_d, resume_run_id=st_d["run_id"], dev_cmd="echo a", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_dr, workflow_runner.EXIT_USAGE, msg=st_dr)

            # P1-04: null policy.original_limits must fail hydration
            repo_ol = Path(tmp) / "repo_ol"
            workflow_runner._init_temp_git_repo(repo_ol)
            db_ol = repo_ol / ".neon-astra" / "state.db"
            rc_ol, st_ol = workflow_runner.run_workflow(repo_ol, db_path=db_ol, dev_cmd="echo ok > ok.txt && git add ok.txt && git commit -m ok", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_ol, workflow_runner.EXIT_OK)
            conn = sqlite3.connect(str(db_ol))
            row = conn.execute("SELECT policy_json FROM runs WHERE run_id = ?", (st_ol["run_id"],)).fetchone()
            pol = json.loads(row[0])
            pol["original_limits"] = None
            conn.execute("UPDATE runs SET policy_json = ? WHERE run_id = ?", (json.dumps(pol), st_ol["run_id"]))
            conn.commit()
            conn.close()
            with workflow_runner.StateStore(db_ol, read_only=True) as ro:
                with self.assertRaises(RuntimeError):
                    ro.inspect_run(st_ol["run_id"])

            # P1-03: SHM-only sidecar beside source DB must not be touched by read-only inspect
            repo_s = Path(tmp) / "repo_shm"
            workflow_runner._init_temp_git_repo(repo_s)
            db_s = repo_s / ".neon-astra" / "state.db"
            rc_s, st_s = workflow_runner.run_workflow(repo_s, db_path=db_s, dev_cmd="echo s > s.txt && git add s.txt && git commit -m s", test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW)
            self.assertEqual(rc_s, workflow_runner.EXIT_OK)
            wal_s = Path(f"{db_s}-wal")
            shm_s = Path(f"{db_s}-shm")
            if wal_s.exists():
                wal_s.unlink()
            shm_s.write_bytes(b"sentinel-shm-bytes")
            before_shm = shm_s.read_bytes()
            with workflow_runner.StateStore(db_s, read_only=True) as ro:
                snap = ro.inspect_run(st_s["run_id"])
                self.assertEqual(snap["run"]["run_id"], st_s["run_id"])
            self.assertEqual(shm_s.read_bytes(), before_shm)



    def test_v318_verdict_stream_usage_discovery_and_design_pin_regressions(self) -> None:
        require_local_git_config()
        with tempfile.TemporaryDirectory() as tmp:
            # P0-01: round2_verdict FAIL must reject even when aggregate verdict is PASS
            repo1 = Path(tmp) / "repo_r2fail"
            workflow_runner._init_temp_git_repo(repo1)
            rc1, st1 = workflow_runner.run_workflow(
                repo1,
                dev_cmd="echo x > x && git add x && git commit -qm x",
                test_cmd="git diff --exit-code", review_cmd="""echo '{"verdict":"PASS","round1_verdict":"PASS","round2_verdict":"FAIL"}'""",
            )
            self.assertEqual(rc1, workflow_runner.EXIT_FAILED, msg=st1)

            # P0-04: 4+ incomplete JSON records must not drop subsequent valid JSON usage
            repo2 = Path(tmp) / "repo_4inc"
            workflow_runner._init_temp_git_repo(repo2)
            bad_stream = '{"tokens":\n' * 5 + '{"tokens":100}\nVerdict: PASS'
            rc2, st2 = workflow_runner.run_workflow(
                repo2,
                dev_cmd="echo x > x && git add x && git commit -qm x",
                test_cmd="git diff --exit-code", review_cmd=[sys.executable, "-c", f"import sys; sys.stdout.write({bad_stream!r})"],
                max_tokens=50,
            )
            self.assertEqual(rc2, workflow_runner.EXIT_CIRCUIT_BREAKER, msg=st2)
            self.assertEqual(st2["usage"]["tokens"], 100)

            # P1-01: Competing partial usage containers must be invariant to JSON key order
            acc_a = {"tokens": 0, "cost_usd": workflow_runner.decimal.Decimal(0)}
            acc_b = {"tokens": 0, "cost_usd": workflow_runner.decimal.Decimal(0)}
            j_a = '{"usage":{"total_tokens":100,"cost_usd":0.5},"metrics":{"total_tokens":100,"cost_usd":0.2},"result":{"total_tokens":100,"cost_usd":0.3}}'
            j_b = '{"metrics":{"total_tokens":100,"cost_usd":0.2},"usage":{"total_tokens":100,"cost_usd":0.5},"result":{"total_tokens":100,"cost_usd":0.3}}'
            workflow_runner._inspect_text_stream(j_a, acc_a, parse_usage=True)
            workflow_runner._inspect_text_stream(j_b, acc_b, parse_usage=True)
            self.assertEqual(acc_a["tokens"], acc_b["tokens"])
            self.assertEqual(acc_a["cost_usd"], acc_b["cost_usd"])

            # P1-03: Discovery budget breaker audit row must record the stage tokens & cost_usd
            repo3 = Path(tmp) / "repo_disc"
            workflow_runner._init_temp_git_repo(repo3)
            bin_dir = Path(tmp) / "bin_disc"
            bin_dir.mkdir()
            amc = bin_dir / "auto-mount-caps"
            amc.write_text(
                """#!/usr/bin/env python3\nprint('{"guardrails":{"selected_mcp_count":0,"secrets_on_disk":false},"usage":{"total_tokens":11,"cost_usd":0.10000000000000001}}')\n""",
                encoding="utf-8",
            )
            amc.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                rc3, st3 = workflow_runner.run_workflow(
                    repo3,
                    query="x",
                    dev_cmd="echo x > x && git add x && git commit -qm x",
                    test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
                    max_cost_usd=0.1,
                )
            finally:
                os.environ["PATH"] = old_path
            self.assertEqual(rc3, workflow_runner.EXIT_CIRCUIT_BREAKER, msg=st3)
            conn = sqlite3.connect(str(repo3 / ".neon-astra" / "state.db"))
            rows = conn.execute("SELECT event, tokens, cost_usd FROM audit_events WHERE stage='DISCOVERY'").fetchall()
            conn.close()
            self.assertTrue(any(ev == "TRIPPED_BUDGET" and t == 11 and abs(c - 0.1) < 1e-9 for ev, t, c in rows), msg=rows)
            self.assertEqual(st3["policy"]["cost_usd_exact"], "0.10000000000000001")

            # P0-03: Transient DESIGN pin failure must persist stage usage so resume cannot bypass budget
            repo4 = Path(tmp) / "repo_dpin"
            workflow_runner._init_temp_git_repo(repo4)
            from unittest.mock import patch
            from na_core.stages import design

            real_git = design._git
            injected = False

            def fail_first_pin(repo, args, *pos, **kw):
                nonlocal injected
                if not injected and args[0] == "update-ref" and args[1].startswith("refs/neon-astra/design/"):
                    injected = True
                    lock = repo4 / ".git" / (args[1] + ".lock")
                    lock.parent.mkdir(parents=True, exist_ok=True)
                    lock.touch(exist_ok=False)
                    try:
                        return real_git(repo, args, *pos, **kw)
                    finally:
                        lock.unlink()
                return real_git(repo, args, *pos, **kw)

            dcmd = """echo d > DESIGN.md && git add DESIGN.md && git commit -qm d && echo '{"usage":{"total_tokens":6}}'"""
            with patch.object(design, "_git", fail_first_pin):
                rc4a, st4a = workflow_runner.run_workflow(
                    repo4,
                    design_cmd=dcmd,
                    dev_cmd="echo x > x && git add x && git commit -qm x",
                    test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
                    max_tokens=10,
                )
            self.assertTrue(injected)
            self.assertEqual(rc4a, workflow_runner.EXIT_FAILED, msg=st4a)
            self.assertEqual(st4a["usage"]["tokens"], 6)
            rc4b, st4b = workflow_runner.run_workflow(
                repo4,
                resume_run_id=st4a["run_id"],
                design_cmd=dcmd,
                dev_cmd="echo x > x && git add x && git commit -qm x",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc4b, workflow_runner.EXIT_CIRCUIT_BREAKER, msg=st4b)
            self.assertEqual(st4b["usage"]["tokens"], 12)

    def test_v319_r18_regressions(self) -> None:
        require_local_git_config()
        # P0-01: _git_full_bytes timeout raises _GitTimeoutError cleanly (no NameError on _kill_process_tree)
        with tempfile.TemporaryDirectory() as td1:
            repo1 = Path(td1) / "repo1"
            workflow_runner._init_temp_git_repo(repo1)
            prev_dl = getattr(workflow_runner._GIT_DEADLINE_LOCAL, "deadline", None)
            try:
                workflow_runner._GIT_DEADLINE_LOCAL.deadline = time.monotonic() + 0.05
                with self.assertRaises(workflow_runner._GitTimeoutError):
                    workflow_runner._git_full_bytes(repo1, ["-c", "alias.slow=!sleep 2", "slow"])
            finally:
                workflow_runner._GIT_DEADLINE_LOCAL.deadline = prev_dl

        # P0-02: Negative verdicts (NOT PASS in JSON, round2_verdict: FAIL in plain text) must reject
        for rev_out in (
            """printf '{"round1_verdict":"PASS","round2_verdict":"NOT PASS"}\n'""",
            """printf 'round1_verdict: PASS\nround2_verdict: FAIL\n'""",
        ):
            with tempfile.TemporaryDirectory() as td2:
                repo2 = Path(td2) / "repo2"
                workflow_runner._init_temp_git_repo(repo2)
                rc2, st2 = workflow_runner.run_workflow(
                    repo2,
                    dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                    test_cmd="git diff --exit-code", review_cmd=rev_out,
                )
                self.assertEqual(rc2, workflow_runner.EXIT_FAILED, msg=st2)
                self.assertIn("rejected", st2.get("error", "").lower(), msg=st2)

        # P0-03: Transient post-command Git RuntimeError still persists stage usage
        with tempfile.TemporaryDirectory() as td3:
            repo3 = Path(td3) / "repo3"
            workflow_runner._init_temp_git_repo(repo3)
            orig_is_clean = workflow_runner._git_is_clean
            raised = {"done": False}
            def _flaky_clean(cwd: Path) -> bool:
                if cwd.resolve() != repo3.resolve() and not raised["done"]:
                    raised["done"] = True
                    raise RuntimeError("transient git ls-files failure")
                return orig_is_clean(cwd)
            workflow_runner._git_is_clean = _flaky_clean  # type: ignore[assignment]
            try:
                rc3, st3 = workflow_runner.run_workflow(
                    repo3,
                    dev_cmd="""echo x > x.txt && git add x.txt && git commit -qm x && echo '{"usage":{"total_tokens":8}}'""",
                    test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
                    max_tokens=10,
                )
            finally:
                workflow_runner._git_is_clean = orig_is_clean  # type: ignore[assignment]
            self.assertEqual(rc3, workflow_runner.EXIT_FAILED, msg=st3)
            self.assertEqual(st3["usage"]["tokens"], 8, msg=st3)

        # P0-04: Balanced malformed JSON framing still captures valid inner usage line
        acc: dict[str, Any] = {"tokens": 0, "cost_usd": decimal.Decimal(0), "reject": None, "approve": None, "parse_error": None, "malformed_verdict": None}
        workflow_runner._inspect_text_stream('{\n{"tokens":100}\n}\nPASS\n', acc, parse_usage=True)
        self.assertEqual(acc["tokens"], 100, msg=acc)
        self.assertTrue(acc["parse_error"], msg=acc)

        # P1-01: Interrupted DISCOVERY persists DISCOVERY INTERRUPTED audit with usage (not INIT 0/0.0)
        with tempfile.TemporaryDirectory() as td5:
            repo5 = Path(td5) / "repo5"
            workflow_runner._init_temp_git_repo(repo5)
            bin_dir = Path(td5) / "bin"
            bin_dir.mkdir()
            am = bin_dir / "auto-mount-caps"
            am.write_text(
                "#!/bin/sh\necho '{\"tokens\":11,\"cost_usd\":0.25}'\nkill -TERM " + str(os.getpid()) + "\nsleep 5\n",
                encoding="utf-8",
            )
            am.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                rc5, st5 = workflow_runner.run_workflow(
                    repo5,
                    query="check discovery interrupt",
                    dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                    test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
                )
            finally:
                os.environ["PATH"] = old_path
            self.assertEqual(rc5, 128 + signal.SIGTERM, msg=st5)
            con = sqlite3.connect(repo5 / ".neon-astra" / "state.db")
            try:
                rows = con.execute("SELECT stage, event, tokens, cost_usd FROM audit_events WHERE event='INTERRUPTED'").fetchall()
            finally:
                con.close()
            self.assertEqual(len(rows), 1, msg=rows)
            self.assertEqual(rows[0][0], "DISCOVERY", msg=rows)
            self.assertEqual(rows[0][2], 11, msg=rows)
            self.assertAlmostEqual(float(rows[0][3]), 0.25, places=6)

        # P1-03: DESIGN stage modifying non-DESIGN.md file fails with DESIGN_CODE_VIOLATION
        with tempfile.TemporaryDirectory() as td6:
            repo6 = Path(td6) / "repo6"
            workflow_runner._init_temp_git_repo(repo6)
            rc6, st6 = workflow_runner.run_workflow(
                repo6,
                design_cmd="echo d > DESIGN.md && echo evil > app.py && git add DESIGN.md app.py && git commit -qm bad_design",
                dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc6, workflow_runner.EXIT_FAILED, msg=st6)
            self.assertIn("DESIGN.md", st6.get("error", ""), msg=st6)

    def test_v320_r19_regressions(self) -> None:
        require_local_git_config()
        # P0-01: R2 FAIL (space-separated), NOT_PASS, and JSON null verdict must reject
        for rev_out in (
            """printf 'PASS\nR2 FAIL\n'""",
            """printf '{"round1_verdict":"PASS","round2_verdict":"NOT_PASS"}\n'""",
            """printf '{"round1_verdict":"PASS","round2_verdict":null}\n'""",
        ):
            with tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                workflow_runner._init_temp_git_repo(repo)
                rc, st = workflow_runner.run_workflow(
                    repo,
                    dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                    test_cmd="git diff --exit-code", review_cmd=rev_out,
                )
                self.assertEqual(rc, workflow_runner.EXIT_FAILED, msg=(rev_out, st))

        # P0-02: Intermediate PASS agent_message followed by empty final agent_message must reject
        with tempfile.TemporaryDirectory() as td2:
            repo2 = Path(td2) / "repo2"
            workflow_runner._init_temp_git_repo(repo2)
            codex_empty_final = """printf '{"type":"item.completed","item":{"type":"agent_message","text":"PASS"}}\n{"type":"item.completed","item":{"type":"agent_message","text":""}}\n'"""
            rc2, st2 = workflow_runner.run_workflow(
                repo2,
                dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                test_cmd="git diff --exit-code", review_cmd=codex_empty_final,
            )
            self.assertEqual(rc2, workflow_runner.EXIT_FAILED, msg=st2)

        # P1-02: Rejected DESIGN commit modifying app.py must NOT remain pinned in refs/neon-astra/design/<run_id>
        with tempfile.TemporaryDirectory() as td3:
            repo3 = Path(td3) / "repo3"
            workflow_runner._init_temp_git_repo(repo3)
            rc3, st3 = workflow_runner.run_workflow(
                repo3,
                design_cmd="echo d > DESIGN.md && echo bad > app.py && git add DESIGN.md app.py && git commit -qm bad_design",
                dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc3, workflow_runner.EXIT_FAILED, msg=st3)
            pin_check = subprocess.run(
                ["git", "rev-parse", "--verify", "-q", f"refs/neon-astra/design/{st3['run_id']}"],
                cwd=str(repo3),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(pin_check.returncode, 0, msg=f"rejected DESIGN commit was pinned: {pin_check.stdout}")


    def test_v321_r20_regressions(self) -> None:
        require_local_git_config()
        # P0-01 + P0-02 + P0-03: Bracketed/emoji reject, empty/PENDING/dict strict verdict, and Codex turn.failed must reject
        for rev_out in (
            """printf 'PASS\n[R2] BLOCKED\n'""",
            """printf 'PASS\nR2 ❌ FAIL\n'""",
            """printf '{"round1_verdict":"PASS","round2_verdict":""}\n'""",
            """printf '{"round1_verdict":"PASS","round2_verdict":"PENDING"}\n'""",
            """printf '{"round1_verdict":"PASS","round2_verdict":{"value":"FAIL"}}\n'""",
            """printf '{"type":"item.completed","item":{"type":"agent_message","text":"PASS"}}\n{"type":"turn.failed","error":{"message":"review interrupted"}}\n'""",
        ):
            with tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                workflow_runner._init_temp_git_repo(repo)
                rc, st = workflow_runner.run_workflow(
                    repo,
                    dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                    test_cmd="git diff --exit-code", review_cmd=rev_out,
                )
                self.assertEqual(rc, workflow_runner.EXIT_FAILED, msg=(rev_out, st))

        # P1-01 (failed DESIGN symlink) & P1-02 (DESIGN commit + revert of src/app.py)
        with tempfile.TemporaryDirectory() as td2:
            repo2 = Path(td2) / "repo2"
            workflow_runner._init_temp_git_repo(repo2)
            rc_rev, st_rev = workflow_runner.run_workflow(
                repo2,
                design_cmd=(
                    "mkdir -p src && echo x > src/app.py && git add src/app.py && git commit -qm code && "
                    "git rm -q src/app.py && echo d > DESIGN.md && git add DESIGN.md && git commit -qm design"
                ),
                dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc_rev, workflow_runner.EXIT_FAILED, msg=st_rev)

        with tempfile.TemporaryDirectory() as td3:
            repo3 = Path(td3) / "repo3"
            workflow_runner._init_temp_git_repo(repo3)
            rc_sym, st_sym = workflow_runner.run_workflow(
                repo3,
                design_cmd="ln -s /etc/passwd DESIGN.md && git add DESIGN.md && git commit -qm sym && exit 1",
                dev_cmd="echo a > a.txt && git add a.txt && git commit -qm a",
                test_cmd="git diff --exit-code", review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc_sym, workflow_runner.EXIT_FAILED, msg=st_sym)
            pin_sym = subprocess.run(
                ["git", "rev-parse", "--verify", "-q", f"refs/neon-astra/design/{st_sym['run_id']}"],
                cwd=str(repo3),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(pin_sym.returncode, 0, msg="failed symlink DESIGN was pinned")

        # P1-03: Over-budget deploy_check interrupted by SIGTERM must roll back main immediately
        with tempfile.TemporaryDirectory() as td4:
            repo4 = Path(td4) / "repo4"
            workflow_runner._init_temp_git_repo(repo4)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo4), capture_output=True, text=True, check=True).stdout.strip()
            marker = Path(td4) / "deploy_ready"
            runner_py = Path(__file__).resolve().parent.parent / "scripts" / "workflow_runner.py"
            deploy_cmd = (
                r"""printf '{"tokens": 11}\n'; touch """ + f'"{marker}"; sleep 30'
            )
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(runner_py),
                    "--repo",
                    str(repo4),
                    "--dev-cmd",
                    "echo a > a.txt && git add a.txt && git commit -qm a",
                    "--test-cmd", "git diff --exit-code", "--review-cmd",
                    PASS_REVIEW,
                    "--deploy-check-cmd",
                    deploy_cmd,
                    "--max-tokens",
                    "10",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 15.0
                while not marker.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), msg="deploy_check never started")
                time.sleep(0.15)
                proc.terminate()
                out_s, err_s = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
            head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo4), capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(head_after, base_sha, msg=f"over-budget deploy was not rolled back on SIGTERM: out={out_s} err={err_s}")

    @unittest.skipIf(os.geteuid() == 0, "chmod 0555 does not restrict root")
    def test_readonly_checkout(self):
        require_local_git_config()
        # P0-04 + P1-02: partial checkout failure (un-unlinkable deleted file in read-only subdir)
        # fails closed and cleans up newly added files & resets index
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            locked_dir = repo / "locked"
            locked_dir.mkdir()
            (locked_dir / "old.txt").write_text("old\n", encoding="utf-8")
            (repo / "keep.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            subprocess.run(["git", "checkout", "-b", "cand"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (locked_dir / "old.txt").unlink()
            (repo / "new_file.txt").write_text("added\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "cand"], cwd=repo, check=True, stdout=subprocess.PIPE)
            cand_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            os.chmod(locked_dir, 0o555)
            try:
                with self.assertRaises(RuntimeError):
                    workflow_runner._transition_target_ref_safe(repo, "refs/heads/main", base_sha, cand_sha, op_name="TEST")
            finally:
                os.chmod(locked_dir, 0o755)
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), base_sha)
            self.assertFalse((repo / "new_file.txt").exists())
            self.assertTrue((locked_dir / "old.txt").exists())
            self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo, text=True).strip(), "")

    def test_v322_r21_regressions(self) -> None:
        require_local_git_config()
        # P0-01: parenthesized/bracketed reviewer qualifier in reject verdict
        ok1, r1 = workflow_runner._evaluate_review_verdict("R2 (Astra): BLOCKED\nR1: APPROVE\n", "")
        self.assertFalse(ok1)
        ok2, r2 = workflow_runner._evaluate_review_verdict("R2 [Astra]: REJECT\nR1: APPROVE\n", "")
        self.assertFalse(ok2)

        # P0-02: subordinate JSON object {"tests":{"status":"PASS"}} must not approve
        ok3, r3 = workflow_runner._evaluate_review_verdict('{"tests": {"status": "PASS"}, "review": "incomplete"}', "")
        self.assertFalse(ok3)
        ok4, r4 = workflow_runner._evaluate_review_verdict('{"result": {"status": "PASS"}}', "")
        self.assertTrue(ok4)
        ok5, r5 = workflow_runner._evaluate_review_verdict('{"tests": {"status": "BLOCKED"}, "result": {"status": "PASS"}}', "")
        self.assertFalse(ok5)

        # P0-03: existing 0-byte state.db + non-empty -wal sidecar fails closed
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.db"
            db_path.write_bytes(b"")
            (Path(td) / "state.db-wal").write_bytes(b"fake-wal-bytes")
            with self.assertRaises(RuntimeError) as ctx:
                workflow_runner.StateStore(db_path)
            self.assertIn("sidecar", str(ctx.exception).lower())

        # P1-03: partial submodule rollback restores original symbolic branch
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sub_src = root / "sub_src"
            sub_src.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=sub_src, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=sub_src, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=sub_src, check=True)
            (sub_src / "a.txt").write_text("1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=sub_src, check=True)
            subprocess.run(["git", "commit", "-m", "s1"], cwd=sub_src, check=True, stdout=subprocess.PIPE)
            s1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub_src, text=True).strip()
            (sub_src / "a.txt").write_text("2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=sub_src, check=True)
            subprocess.run(["git", "commit", "-m", "s2"], cwd=sub_src, check=True, stdout=subprocess.PIPE)
            s2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub_src, text=True).strip()

            sub_dir = root / "sub_live"
            subprocess.run(["git", "clone", str(sub_src), str(sub_dir)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "checkout", "-B", "feature", s1], cwd=sub_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            orig_sym = subprocess.check_output(["git", "symbolic-ref", "-q", "HEAD"], cwd=sub_dir, text=True).strip()
            self.assertEqual(orig_sym, "refs/heads/feature")
            # Detach to s2, then restore via _restore_submodule_head
            subprocess.run(["git", "checkout", "--detach", s2], cwd=sub_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            workflow_runner._restore_submodule_head(sub_dir, s1, orig_sym)
            self.assertEqual(subprocess.check_output(["git", "symbolic-ref", "-q", "HEAD"], cwd=sub_dir, text=True).strip(), "refs/heads/feature")
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=sub_dir, text=True).strip(), s1)

        # P1-04: edit+revert DESIGN.md in candidate history is detected via git log --full-history
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "DESIGN.md").write_text("# Design v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            (repo / "DESIGN.md").write_text("# Tampered\n", encoding="utf-8")
            subprocess.run(["git", "add", "DESIGN.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "tamper"], cwd=repo, check=True, stdout=subprocess.PIPE)
            (repo / "DESIGN.md").write_text("# Design v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "DESIGN.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "revert"], cwd=repo, check=True, stdout=subprocess.PIPE)
            cand_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            # Net diff is empty, but --full-history catches the intermediate tamper
            self.assertEqual(subprocess.check_output(["git", "diff", "--name-only", base_sha, cand_sha, "--", "DESIGN.md"], cwd=repo, text=True).strip(), "")
            hist = subprocess.check_output(["git", "log", "--format=%H", "--full-history", "-m", "-n", "1", f"{base_sha}..{cand_sha}", "--", "DESIGN.md"], cwd=repo, text=True)
            self.assertTrue(bool(hist.strip()))

    def test_v322_e2e_design_build_review_promote_done(self) -> None:
        require_local_git_config()
        """Full E2E happy path: --design-cmd -> build -> review -> promote -> DONE."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)

            design_cmd = (
                "python3 -c \"from pathlib import Path; "
                "Path('DESIGN.md').write_text('# Spec v1\\n', encoding='utf-8')\" "
                "&& git add DESIGN.md && git commit -m 'design'"
            )
            build_cmd = (
                "python3 -c \"from pathlib import Path; "
                "Path('app.py').write_text('x = 2\\n', encoding='utf-8')\" "
                "&& git add app.py && git commit -m 'feat'"
            )
            review_cmd = PASS_REVIEW

            proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(workflow_runner.__file__)),
                    "--repo", str(repo),
                    "--module", "core",
                    "--design-cmd", design_cmd,
                    "--dev-cmd", build_cmd,
                    "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd,
                    "--deploy-check-cmd", "python3 -c 'print(1)'",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"CLI failed rc={proc.returncode}, stdout={proc.stdout}, stderr={proc.stderr}")
            state = json.loads(proc.stdout)
            self.assertEqual(state.get("status"), "DONE")
            self.assertEqual((repo / "DESIGN.md").read_text(encoding="utf-8"), "# Spec v1\n")
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 2\n")

    def test_r22_p0_01_subordinate_message_cannot_approve_review(self) -> None:
        require_local_git_config()
        """Nested non-envelope message='PASS' must not approve an incomplete review."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
            orig_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            build_cmd = "python3 -c \"from pathlib import Path; Path('app.py').write_text('x = 2\\n')\" && git add app.py && git commit -m feat"
            review_cmd = 'python3 -c "import json; print(json.dumps({\\"tests\\": {\\"message\\": \\"PASS\\"}, \\"review\\": \\"incomplete\\"}))"'
            proc = subprocess.run(
                [sys.executable, str(Path(workflow_runner.__file__)), "--repo", str(repo), "--module", "core", "--dev-cmd", build_cmd, "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertNotEqual(proc.returncode, 0, f"expected failure, got rc=0 stdout={proc.stdout}")
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), orig_sha)

    def test_r22_p0_02_file_dir_transition_promote_and_rollback(self) -> None:
        require_local_git_config()
        """Valid file<->directory transitions must succeed on both promotion and rollback."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "bin" / "tool").mkdir(parents=True)
            (repo / "bin" / "tool" / "run").write_text("echo ok\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
            orig_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            # Dir -> file on promote, then file -> dir on rollback (deploy check fails)
            build_cmd = "git mv bin/tool/run bin/tmp && rmdir bin/tool && git mv bin/tmp bin/tool && git commit -qm flatten"
            review_cmd = PASS_REVIEW
            proc = subprocess.run(
                [
                    sys.executable, str(Path(workflow_runner.__file__)),
                    "--repo", str(repo), "--module", "core",
                    "--dev-cmd", build_cmd, "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd,
                    "--deploy-check-cmd", "exit 1",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertEqual(proc.returncode, 5, f"expected ROLLED_BACK (5), got rc={proc.returncode} out={proc.stdout} err={proc.stderr}")
            state = json.loads(proc.stdout)
            self.assertEqual(state.get("status"), "ROLLED_BACK")
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), orig_sha)
            self.assertTrue((repo / "bin" / "tool" / "run").is_file())

    def test_r23_p0_01_and_p0_02_subordinate_agent_and_test_verdicts_cannot_approve(self) -> None:
        require_local_git_config()
        """Nested agent_message, test_verdict, and 'Test verdict: PASS' must not approve."""
        payloads = [
            'python3 -c "import json; print(json.dumps({\\"tests\\": {\\"type\\": \\"item.completed\\", \\"item\\": {\\"type\\": \\"agent_message\\", \\"text\\": \\"PASS\\"}}, \\"review\\": \\"incomplete\\"}))"',
            'python3 -c "import json; print(json.dumps({\\"test_verdict\\": \\"PASS\\", \\"review\\": \\"incomplete\\"}))"',
            'python3 -c "print(\\"Test verdict: PASS\\nReview incomplete\\")"',
        ]
        for idx, review_cmd in enumerate(payloads):
            with self.subTest(case=idx), tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
                orig_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                build_cmd = "python3 -c \"from pathlib import Path; Path('app.py').write_text('x = 2\\n')\" && git add app.py && git commit -m feat"
                proc = subprocess.run(
                    [sys.executable, str(Path(workflow_runner.__file__)), "--repo", str(repo), "--module", "core", "--dev-cmd", build_cmd, "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.assertNotEqual(proc.returncode, 0, f"case {idx} should fail, got rc=0 out={proc.stdout}")
                self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), orig_sha)

    def test_r23_p0_03_dir_to_symlink_rollback_succeeds(self) -> None:
        require_local_git_config()
        """Replacing a tracked symlink with a directory and rolling back must not follow the restored symlink."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            (repo / "bin" / "v2").mkdir(parents=True)
            (repo / "bin" / "v2" / "run").write_text("echo v2\n", encoding="utf-8")
            os.symlink("v2", repo / "bin" / "tool")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
            orig_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            build_cmd = "rm bin/tool && mkdir -p bin/tool && echo 'echo v3' > bin/tool/run && git add -A && git commit -qm replace_symlink"
            review_cmd = PASS_REVIEW
            proc = subprocess.run(
                [
                    sys.executable, str(Path(workflow_runner.__file__)),
                    "--repo", str(repo), "--module", "core",
                    "--dev-cmd", build_cmd, "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd,
                    "--deploy-check-cmd", "exit 1",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertEqual(proc.returncode, 5, f"expected ROLLED_BACK (5), got rc={proc.returncode} out={proc.stdout} err={proc.stderr}")
            state = json.loads(proc.stdout)
            self.assertEqual(state.get("status"), "ROLLED_BACK")
            self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), orig_sha)
            self.assertTrue((repo / "bin" / "tool").is_symlink())
            self.assertEqual(os.readlink(repo / "bin" / "tool"), "v2")

    def test_r24_p0_01_multiline_subordinate_verdict_cannot_approve(self) -> None:
        require_local_git_config()
        """Bare PASS under a subordinate heading or followed by incomplete review must not approve."""
        cases = [
            "printf 'Test verdict:\\n  PASS\\nReview incomplete\\n'",
            "printf '## Test verdict\\n**PASS**\\n\\n## Review\\nIncomplete\\n'",
            "printf '## Tests\\nResult: PASS\\n\\n## Review\\nIncomplete\\n'",
            'python3 -c "import json; print(json.dumps({\\"type\\": \\"item.completed\\", \\"item\\": {\\"type\\": \\"agent_message\\", \\"text\\": \\"## Tests\\nResult: PASS\\n\\n## Review\\nIncomplete\\"}}))"',
        ]
        for idx, review_cmd in enumerate(cases):
            with self.subTest(case=idx), tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
                (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.PIPE)
                orig_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

                build_cmd = "python3 -c \"from pathlib import Path; Path('app.py').write_text('x = 2\\n')\" && git add app.py && git commit -m feat"
                proc = subprocess.run(
                    [sys.executable, str(Path(workflow_runner.__file__)), "--repo", str(repo), "--module", "core", "--dev-cmd", build_cmd, "--test-cmd", "git diff --exit-code", "--review-cmd", review_cmd],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                self.assertNotEqual(proc.returncode, 0, f"case {idx} should fail, got rc=0 out={proc.stdout}")
                self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), orig_sha)

if __name__ == "__main__":
    unittest.main()
