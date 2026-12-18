"""Finite graphs, bound approvals and crash recovery against real Git and SQLite."""
import contextlib
import copy
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_helpers import setUpModule
from test_v44_hardening import _init_repo
from test_v45_control_plane_and_trust import OPTIONS, endpoint
import workflow_runner as runner
from na_core import config, git_cas, graph_engine as graph, release, saga


class GraphTests(unittest.TestCase):
    def test_typed_predicates(self):
        for op, value in (("gt", 1), ("in", [1, 2]), ("eq", 2)):
            self.assertTrue(graph.predicate(dict(op=op, field="round", value=value), {"round": 2}))
        for test in (dict(op="eq", field="round", value=True), dict(op="exec", field="round", value=1),
                     dict(op="gt", field="stage", value="x"), dict(op="in", field="round", value=[]),
                     dict(op="eq", field="round", value=1, code="1"), "import os"):
            with self.assertRaises(ValueError):
                graph.predicate(test, {"round": 2})

    def test_no_shortcut_dead_end_or_unbounded_graph(self):
        for change in ({"to": "RELEASE"}, {"from": "UNKNOWN"}, {"event": "bad"}, {"to": []},
                       {"when": {"op": "eq", "field": "event", "value": "finished"}}):
            data = copy.deepcopy(graph.DEFAULT_GRAPH)
            data["edges"][0].update(change)
            with self.assertRaises(ValueError):
                graph.validate_graph(data)
        for bad in (0, -1, True, 2.5, "3"):
            with self.assertRaises(ValueError):
                graph.validate_graph(graph.DEFAULT_GRAPH | {"max_transitions": bad})
        with self.assertRaises(ValueError):
            graph.validate_graph(graph.DEFAULT_GRAPH | {"edges": graph.DEFAULT_GRAPH["edges"][:-1]})

    def test_legacy_and_v5_formula(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.json"
            path.write_text('{"defaults":{"max_iterations":0}}')
            self.assertEqual(config.load_formula(path), {"max_iterations": 0})
            data = config.load_formula("feature")
            self.assertEqual(data["graph"], graph.DEFAULT_GRAPH)
            self.assertEqual(len(data["formula_sha256"]), 64)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = _init_repo(self.root / "repo")
        self.db = self.root / "ledger"
        self.head = git_cas._git_ref_sha(self.repo, "HEAD")

    def run_case(self, **options):
        return runner.run_workflow(self.repo, db_path=self.db, **(OPTIONS | options))

    def events(self, run_id):
        with runner.StateStore(self.db, read_only=True) as store:
            self.assertTrue(store.verify_audit_chain(run_id))
            return store.list_audit_events(run_id, limit=500)

    def pause(self, **options):
        rc, state = self.run_case(**options)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER, state.get("error"))
        self.assertEqual(state["status"], "AWAITING_APPROVAL")
        pending = state["policy"]["pending_approval"]
        self.assertEqual(pending, json.loads(state["approval_brief"]))
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))
        return state["run_id"], pending["checkpoint_id"]

    def approve(self, rid, cid, **opts):
        stream = io.StringIO(cid + "\n")
        stream.isatty = lambda: True
        with patch("sys.stdin", stream), contextlib.redirect_stderr(io.StringIO()):
            return runner.run_workflow(self.repo, db_path=self.db, resume_run_id=rid, approve_checkpoint=cid, **opts)

    def test_finite_when_iterations_disabled(self):
        data = graph.DEFAULT_GRAPH | {"max_transitions": 3}
        rc, state = self.run_case(graph=data, max_iterations=0)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER, state.get("error"))
        self.assertEqual(state["status"], "TRIPPED_GRAPH")
        rid = state["run_id"]
        rc, _ = self.run_case(graph=data, resume_run_id=rid)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(sum(e["event"] in {"STEP_START", "GRAPH_EDGE"} for e in self.events(rid)), 3)
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))

    def test_guarded_edge_and_formula_pin(self):
        data = copy.deepcopy(graph.DEFAULT_GRAPH)
        data["edges"][0]["when"] = {"op": "eq", "field": "mode", "value": "optimization_loop"}
        rc, state = self.run_case(graph=data)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER)
        rc, changed = self.run_case(resume_run_id=state["run_id"])
        self.assertEqual(rc, runner.EXIT_USAGE)
        self.assertIn("formula changed", changed["error"])

    def test_branch_path_and_size_are_bound(self):
        rid, cid = self.pause(protected_branches="main", protected_paths="src/**", max_diff_bytes=1, max_diff_files=0)
        detail, = [e["detail"] for e in self.events(rid) if e["event"] == "CHECKPOINT_REQUIRED"]
        self.assertEqual(set(detail["reasons"]), {"protected_branch", "protected_path", "max_diff_files", "max_diff_bytes"})
        self.assertEqual(detail["target_sha"], self.head)
        self.assertEqual(detail["target_ref"], "refs/heads/main")
        self.assertEqual(detail.pop("checkpoint_hash"), graph.digest(detail))
        self.assertNotEqual(self.approve(rid, cid, protected_paths="elsewhere")[0], 0)
        self.assertEqual(self.approve(rid, cid)[0], 0)
        self.assertNotEqual(self.approve(rid, cid)[0], 0)
        self.assertEqual(sum(e["event"] == "CHECKPOINT_CONSUMED" for e in self.events(rid)), 1)

    def test_noninteractive_wrong_id_and_handoff_cannot_approve(self):
        rid, cid = self.pause(protected_paths="src")
        with runner.StateStore(self.db) as store:
            for action in ("pause", "take-over", "resume"):
                with self.assertRaises(ValueError):
                    store.handoff(rid, action, owner="operator")
        with patch("sys.stdin", io.StringIO(cid + "\n")):
            self.assertNotEqual(self.run_case(resume_run_id=rid, approve_checkpoint=cid)[0], 0)
        self.assertNotEqual(self.approve(rid, "wrong")[0], 0)
        self.assertNotEqual(self.run_case(resume_run_id=rid)[0], 0)
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))

    def test_concurrent_replay(self):
        rid, cid = self.pause(max_diff_files=0)
        stream = io.StringIO((cid + "\n") * 2)
        stream.isatty = lambda: True
        with patch("sys.stdin", stream), contextlib.redirect_stderr(io.StringIO()), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.run_case(resume_run_id=rid, approve_checkpoint=cid)[0], range(2)))
        self.assertEqual(results.count(0), 1)
        self.assertEqual(sum(e["event"] == "CHECKPOINT_CONSUMED" for e in self.events(rid)), 1)

    def test_head_change_invalidates_even_after_return(self):
        rid, cid = self.pause(max_diff_bytes=0)
        subprocess.run(["git", "switch", "-qc", "other"], cwd=self.repo, check=True)
        self.assertNotEqual(self.approve(rid, cid)[0], 0)
        subprocess.run(["git", "switch", "-q", "main"], cwd=self.repo, check=True)
        self.assertNotEqual(self.approve(rid, cid)[0], 0)
        self.assertIn("CHECKPOINT_INVALIDATED", [e["event"] for e in self.events(rid)])

    def test_stale_target_and_expiry(self):
        rid, cid = self.pause(protected_branches="*")
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "other"], cwd=self.repo, check=True)
        changed = git_cas._git_ref_sha(self.repo, "HEAD")
        self.assertNotEqual(self.approve(rid, cid)[0], 0)
        self.assertEqual(git_cas._git_ref_sha(self.repo, "HEAD"), changed)

    def test_expired_approval(self):
        rid, cid = self.pause(protected_branches="*")
        with patch("time.time", return_value=time.time() + 7200):
            self.assertNotEqual(self.approve(rid, cid)[0], 0)
        self.assertIn("CHECKPOINT_INVALIDATED", [e["event"] for e in self.events(rid)])

    def test_candidate_changed_during_confirmation(self):
        rid, cid = self.pause(max_diff_files=0)
        with runner.StateStore(self.db, read_only=True) as store:
            wt = Path(store.load_run(rid)["integration_worktree"]["path"])
        stream = io.StringIO()
        stream.isatty = lambda: True

        def confirm():
            subprocess.run(["git", "commit", "--allow-empty", "-qm", "other"], cwd=wt, check=True)
            return cid + "\n"

        stream.readline = confirm
        with patch("sys.stdin", stream), contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(self.run_case(resume_run_id=rid, approve_checkpoint=cid)[0], 0)
        self.assertNotIn("CHECKPOINT_CONSUMED", [e["event"] for e in self.events(rid)])

    def test_advisory_approval_still_requires_review(self):
        with endpoint("escalate") as (url, _), patch.dict(os.environ, {"JEV_API_KEY": os.urandom(16).hex()}):
            opts = OPTIONS | dict(jev_mode="advisory", jev_endpoint=url)
            rid, cid = self.pause(**opts)
            rc, state = self.approve(rid, cid, **opts)
            self.assertEqual(rc, 0, state.get("error"))
            self.assertIn("REVIEW", state["completed_stages"])


class Crash(BaseException):
    pass


class SagaTests(unittest.TestCase):
    setUp = WorkflowTests.setUp
    run_case = WorkflowTests.run_case
    events = WorkflowTests.events

    def crash_run(self, event, after):
        original = runner.StateStore.save_run

        def fault(store, state, **kw):
            match = (kw.get("audit") or {}).get("event") == event
            if match and not after:
                raise Crash()
            original(store, state, **kw)
            if match:
                raise Crash()

        with patch.object(runner.StateStore, "save_run", fault), self.assertRaises(Crash):
            self.run_case(deploy_check_cmd="false")
        with runner.StateStore(self.db, read_only=True) as store:
            rid = store.load_run("latest")["run_id"]
        rc, state = self.run_case(resume_run_id=rid, deploy_check_cmd="false")
        self.assertEqual(rc, runner.EXIT_ROLLED_BACK, state.get("error"))
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))
        self.assertEqual(sum(e["event"] == "compensation_executed" for e in self.events(rid)), 1)
        self.assertTrue(git_cas._git_is_clean(self.repo, exclude_ledger=True))

    def test_before_forward_cas(self):
        self.crash_run("compensation_registered", True)

    def test_after_forward_cas(self):
        self.crash_run("compensation_completed", False)

    def test_before_reverse_cas(self):
        self.crash_run("compensation_intent", True)

    def test_after_reverse_cas(self):
        self.crash_run("compensation_executed", False)

    def test_after_compensation_journal(self):
        self.crash_run("compensation_executed", True)

    def test_lifo_restored_diverged_and_irreversible(self):
        events = []
        ctx = SimpleNamespace(state={"run_id": "r", "policy": {}}, repo=self.repo,
                              store=SimpleNamespace(save_run=lambda state, audit: events.append(audit)))
        for i in range(2):
            old = git_cas._git_ref_sha(self.repo, "HEAD")
            subprocess.run(["git", "commit", "--allow-empty", "-qm", str(i)], cwd=self.repo, check=True)
            new = git_cas._git_ref_sha(self.repo, "HEAD")
            saga.journal_intent(ctx, "refs/heads/main", old, new)
            saga.reconcile(ctx)
        latest = ctx.state["policy"]["saga"][-1]
        latest["status"] = "irreversible"
        with self.assertRaises(RuntimeError):
            saga.compensate(ctx)
        latest["status"] = "completed"
        with patch.object(git_cas, "_git_ref_sha", return_value="unexpected"), self.assertRaises(RuntimeError):
            saga.compensate(ctx)
        saga.compensate(ctx)
        saga.compensate(ctx)
        self.assertEqual([e["detail"]["index"] for e in events if e["event"] == "compensation_executed"], [1, 0])
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))

    def test_crash_before_forward_intent(self):
        self.crash_run("compensation_registered", False)

    def test_crash_after_forward_journal(self):
        self.crash_run("compensation_completed", True)

    def test_crash_before_reverse_journal(self):
        self.crash_run("compensation_intent", False)


class BindingTests(unittest.TestCase):
    setUp = WorkflowTests.setUp
    run_case = WorkflowTests.run_case
    events = WorkflowTests.events
    pause = WorkflowTests.pause
    approve = WorkflowTests.approve

    def test_removed_pending_approval_cannot_bypass(self):
        rid, _ = self.pause(max_diff_files=0)
        with runner.StateStore(self.db) as store:
            state = store.load_run(rid)
            state["policy"].pop("pending_approval")
            state["status"] = "RUNNING"
            store.save_run(state)
        rc, state = self.run_case(resume_run_id=rid)
        self.assertEqual(rc, runner.EXIT_USAGE)
        self.assertIn("audit chain", state["error"])
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "HEAD"))

    def test_recheck_before_cas(self):
        rid, cid = self.pause(protected_paths="src")
        original = saga.journal_intent

        def change(*args):
            original(*args)
            subprocess.run(["git", "switch", "-qc", "other"], cwd=self.repo, check=True)

        with patch.object(saga, "journal_intent", change), patch.object(release, "_promote_target_safe") as promote:
            self.assertNotEqual(self.approve(rid, cid)[0], 0)
            promote.assert_not_called()
        self.assertEqual(self.head, git_cas._git_ref_sha(self.repo, "main"))

    def test_approval_crash_requires_fresh_id(self):
        rid, cid = self.pause(max_diff_bytes=1)
        with patch.object(release, "_promote_target_safe", side_effect=Crash), self.assertRaises(Crash):
            self.approve(rid, cid)
        self.assertNotEqual(self.approve(rid, cid)[0], 0)
        rc, state = self.run_case(resume_run_id=rid)
        self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER)
        self.assertNotEqual(cid, state["policy"]["pending_approval"]["checkpoint_id"])

    def test_short_raw_hmac_keys_rejected(self):
        with self.assertRaisesRegex(ValueError, "32 bytes"):
            runner.StateStore(self.db, hmac_key=os.urandom(31))
        with runner.StateStore(self.db) as store, self.assertRaisesRegex(ValueError, "32 bytes"):
            store.verify_audit_chain("unknown", hmac_key=os.urandom(31))
