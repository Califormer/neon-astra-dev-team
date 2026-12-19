"""Parallel coordination, Git recovery and command failover with live SQLite and Git."""

import json
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow_runner as runner
from na_core import config, git_cas
from na_core.ledger import FileClaimConflict, StateStore


BUILD = "echo built > shared.txt && git commit -qam build"


class TestStageFive(unittest.TestCase):
    def setUp(self):
        require_local_git_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.db = self.repo / ".neon-astra/state.db"

    def cli(self, script, *args, expected=0):
        proc = subprocess.run(
            [sys.executable, SCRIPTS / script, *args], text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        return proc.stdout if expected == 0 or script == "workflow_runner.py" else proc.stderr

    def report(self, action, *args, expected=0):
        return self.cli("workflow_report.py", action, "--state-db", self.db, *args, expected=expected)

    def workflow(self, *args, expected=0):
        return json.loads(self.cli(
            "workflow_runner.py", "--repo", self.repo, "--dev-cmd", BUILD,
            "--test-cmd", "true", "--review-cmd", PASS_REVIEW, *args, expected=expected,
        ))

    def events(self, state, event):
        with StateStore(self.db, read_only=True) as store:
            return [e for e in store.list_audit_events(state["run_id"]) if e["event"] == event]

    def test_atomic_claims_across_connections_and_runs(self):
        with StateStore(self.db) as a, StateStore(self.db) as b:
            a.claim_files("one", "ui", ["src/ui", "src/ui"])
            original = a.list_claims("one")
            b.claim_files("one", "ui", ["src/ui"])
            with self.assertRaisesRegex(FileClaimConflict, "ui"):
                b.claim_files("one", "api", ["src/free", "src/ui"])
            self.assertEqual(a.list_claims("one"), original)
            self.assertEqual(len(original), 1)
            b.claim_files("two", "api", ["src/ui"])
            self.assertEqual(a.list_claims("two")[0]["module"], "api")

    def test_claim_cli_and_existing_ledger_upgrade(self):
        with StateStore(self.db) as store:
            store.conn.executescript("DROP TABLE file_claims; DROP TABLE interface_notices;")
        args = ("--run-id", "one", "--module", "ui", "--path", "a", "--path", "b")
        self.report("claim", *args)
        self.report("claim", *args)
        err = self.report("claim", "--run-id", "one", "--module", "api", "--path", "b", expected=1)
        self.assertIn("ui", err)
        rows = json.loads(self.report("claims", "--run-id", "one", "--json"))
        self.assertEqual([(r["module"], r["path"]) for r in rows], [("ui", "a"), ("ui", "b")])
        self.assertIn("path=a", self.report("claims"))
        self.assertEqual(json.loads(self.report("notices", "--json")), [])

    def test_parallel_claim_has_one_winner_and_no_partial_writes(self):
        ready = Barrier(2, timeout=5)

        def claim(store, module):
            ready.wait()
            try:
                store.claim_files("one", module, [module, "shared"])
                return module
            except FileClaimConflict:
                return None

        with StateStore(self.db) as a, StateStore(self.db) as b, ThreadPoolExecutor(2) as pool:
            winners = list(filter(None, pool.map(claim, [a, b], ["api", "ui"])))
            self.assertEqual(len(winners), 1)
            self.assertEqual({r["path"] for r in a.list_claims("one")}, {winners[0], "shared"})

    def test_notice_order_filter_and_cli(self):
        with StateStore(self.db) as store:
            first = store.post_notice("one", "ui", "api", "version 1")
            store.post_notice("one", "ui", "design", "other topic")
            store.post_notice("two", "ui", "api", "other run")
            self.report("notice", "--run-id", "one", "--module", "server",
                        "--topic", "api", "--payload", "version 2\n✓")
            rows = store.list_notices("one", "api")
            self.assertEqual(rows[0]["id"], first)
            self.assertEqual([r["payload"] for r in rows], ["version 1", "version 2\n✓"])
            self.assertEqual(len(store.list_notices("one")), 3)
            self.assertEqual(json.loads(self.report("notices", "--run-id", "one", "--topic", "api", "--json")), rows)
            self.assertIn("other run", self.report("notices"))

    def peer_commit(self):
        git_cas._git(self.repo, ["checkout", "-qb", "peer"])
        (self.repo / "shared.txt").write_text("peer\n")
        git_cas._git(self.repo, ["commit", "-qam", "peer"])
        git_cas._git(self.repo, ["checkout", "-q", "main"])
        return git_cas._git_ref_sha(self.repo, "peer")

    def conflict(self, path, peer, operation="merge"):
        rc, _, _ = git_cas._git(path, [operation, peer], check=False)
        self.assertNotEqual(rc, 0)
        self.assertFalse(git_cas._git_is_clean(path))

    def test_heal_merge_in_linked_worktree(self):
        peer = self.peer_commit()
        wt = self.root / "linked"
        git_cas._git(self.repo, ["worktree", "add", "--detach", str(wt), "main"])
        (wt / "shared.txt").write_text("local\n")
        git_cas._git(wt, ["commit", "-qam", "local"])
        for operation in ("merge", "cherry-pick", "rebase"):
            with self.subTest(operation=operation):
                self.conflict(wt, peer, operation)
                if operation == "merge":
                    self.assertTrue((Path(git_cas._wt_git_dir(wt)) / "MERGE_HEAD").is_file())
                self.assertEqual(git_cas.heal_interrupted_git_state(wt), [operation])
                self.assertEqual(git_cas.heal_interrupted_git_state(wt), [])
                self.assertTrue(git_cas._git_is_clean(wt))
                self.assertEqual((wt / "shared.txt").read_text(), "local\n")

    def test_resume_heals_both_worktrees_and_skips_sync(self):
        peer = self.peer_commit()
        state = self.workflow("--test-cmd", "exit 1", expected=1)
        for wt in (state["worktrees"][0], state["integration_worktree"]):
            self.conflict(Path(wt["path"]), peer)
        git_cas._git(self.repo, ["remote", "add", "origin", str(self.root / "missing")])
        resumed = self.workflow("--sync-main", "--resume", state["run_id"])
        events = self.events(resumed, "GIT_SELF_HEALED")
        self.assertEqual([(e["stage"], e["detail"]["operations"]) for e in events],
                         [("BUILD:default", ["merge"]), ("INTEGRATE", ["merge"])])
        self.assertEqual(resumed["candidate_sha"], state["candidate_sha"])

    def origin(self):
        peer = self.peer_commit()
        remote = self.root / "origin.git"
        git_cas._git(self.repo, ["init", "--bare", "-b", "main", str(remote)])
        git_cas._git(self.repo, ["remote", "add", "origin", str(remote)])
        git_cas._git(self.repo, ["push", "origin", "peer:main"])
        return peer

    def test_sync_main_fast_forward(self):
        new = self.origin()
        state = self.workflow("--sync-main", "--design-cmd", "grep -qx peer shared.txt")
        self.assertEqual(state["pre_merge_sha"], new)
        self.assertTrue(git_cas._git_is_ancestor(self.repo, new, "HEAD"))

    def test_sync_main_refuses_dirty_and_diverged(self):
        self.origin()
        local = self.repo / "shared.txt"
        local.write_text("preserve\n")
        self.assertIn("clean", self.workflow("--sync-main", expected=1)["error"])
        self.assertEqual(local.read_text(), "preserve\n")
        git_cas._git(self.repo, ["commit", "-qam", "local"])
        head = git_cas._git_ref_sha(self.repo, "HEAD")
        self.assertIn("fast-forward", self.workflow("--sync-main", expected=1)["error"])
        self.assertEqual(git_cas._git_ref_sha(self.repo, "HEAD"), head)
        self.assertEqual(local.read_text(), "preserve\n")

    def test_build_and_review_failover_clean_usage_and_resume(self):
        build = """echo dirty > shared.txt && git add shared.txt && touch extra
echo '{"usage":{"total_tokens":17}}'
exit 7"""
        args = ("--dev-cmd", build, "--fallback-dev-cmd",
                'test -z "$(git status --porcelain)" && grep -qx line1 shared.txt && ' + BUILD,
                "--review-cmd", """echo '{"type":"turn.failed"}' && exit 9""", "--fallback-review-cmd", "grep -qx built shared.txt && " + PASS_REVIEW)
        failed = self.workflow(*args, "--test-cmd", "false", expected=1)
        state = self.workflow(*args, "--resume", failed["run_id"])
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(state["usage"]["tokens"], 17)
        events = self.events(state, "STAGE_FAILOVER")
        self.assertEqual([(e["stage"], e["exit_code"]) for e in events], [("BUILD:default", 7), ("REVIEW", 9)])
        self.assertEqual((self.repo / "shared.txt").read_text(), "built\n")

    def test_failover_timeouts_and_toml(self):
        settings = self.root / "settings.toml"
        settings.write_text(f'sync_main = true\nfallback_dev_cmd = "{BUILD}"\nfallback_review_cmd = {json.dumps(PASS_REVIEW)}\n')
        self.assertTrue(config.load_config(settings)["sync_main"])
        state = self.workflow("--config", settings, "--step-timeout-seconds", "1",
                              "--dev-cmd", "sleep 10", "--review-cmd", "sleep 10")
        self.assertEqual([e["timed_out"] for e in self.events(state, "STAGE_FAILOVER")], [True, True])

    def test_review_rejection_or_mutation_never_fails_over(self):
        for command in (
            "echo BLOCKED", "echo BLOCKED && exit 1",
            """echo '{"type":"turn.failed"}' && echo '{"verdict":"BLOCKED"}' >&2 && exit 2""",
            "chmod 600 shared.txt && exit 1",
        ):
            with self.subTest(command=command):
                state = self.workflow("--review-cmd", command, "--fallback-review-cmd", PASS_REVIEW, expected=1)
                self.assertEqual(self.events(state, "STAGE_FAILOVER"), [])
                self.assertEqual(git_cas._git_ref_sha(self.repo, "HEAD"), self.base)

    def test_failover_respects_budget_and_iteration_limits(self):
        args = ("--dev-cmd", """echo '{"tokens":11}' && exit 1""", "--fallback-dev-cmd", BUILD)
        limited = self.workflow(*args, "--max-tokens", "10", expected=3)
        self.assertEqual(limited["status"], "TRIPPED_BUDGET")
        self.assertEqual(self.events(limited, "STAGE_FAILOVER"), [])
        capped = self.workflow(*args, "--max-iterations", "1", expected=3)
        self.assertEqual(capped["status"], "TRIPPED_MAX_ITERATIONS")
        self.assertEqual(len(self.events(capped, "STEP_START")), 1)
        self.assertEqual(capped["usage"]["tokens"], 11)

    def test_no_build_failover_after_commit_and_no_second_retry(self):
        committed = self.workflow("--dev-cmd", BUILD + " && exit 1", "--fallback-dev-cmd", BUILD, expected=1)
        self.assertEqual(self.events(committed, "STAGE_FAILOVER"), [])
        self.assertNotEqual(git_cas._git_ref_sha(Path(committed["worktrees"][0]["path"]), "HEAD"), self.base)
        failed = self.workflow("--dev-cmd", "exit 1", "--fallback-dev-cmd", "exit 2", expected=1)
        self.assertEqual(len(self.events(failed, "STAGE_FAILOVER")), 1)
        self.assertIn("exited 2", failed["error"])


if __name__ == "__main__":
    unittest.main()
