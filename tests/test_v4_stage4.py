"""CLARIFY, failure lessons and TOML formulas against real Git worktrees and SQLite."""

import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
else:
    from test_helpers import PASS_REVIEW, require_local_git_config, setUpModule
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow_runner as runner
from na_core import config


BUILD = "echo built > result && git add result && git commit -qm build"


class TestStageFour(unittest.TestCase):
    def setUp(self):
        require_local_git_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.base = runner._init_temp_git_repo(self.repo)
        self.db = self.repo / ".neon-astra/state.db"
        self.lessons = self.db.with_name("lessons.jsonl")

    def workflow(self, *args, expected=runner.EXIT_OK):
        proc = subprocess.run(
            [sys.executable, runner.__file__, "--repo", self.repo, "--dev-cmd", BUILD,
             "--test-cmd", "true", "--review-cmd", PASS_REVIEW, *args],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, expected, proc.stderr or proc.stdout)
        return json.loads(proc.stdout)

    def checkpoints(self, state):
        with runner.StateStore(self.db, read_only=True) as store:
            snap = store.inspect_run(state["run_id"])
        return {row["stage"]: row for row in snap["checkpoints"]}

    def assert_lesson(self, state, stage, index=-1):
        lines = self.lessons.read_text().splitlines()
        entry = json.loads(lines[index])
        self.assertTrue(entry.pop("ts"))
        fields = ("run_id", "status", "error", "mode", "candidate_sha")
        self.assertEqual(entry, {"stage": stage, **{k: state[k] for k in fields}})

    def test_clarify_detached_contract_environment_and_checkpoint(self):
        contract = self.root / "agreed scope.md"
        contract.write_bytes(b"Keep public API stable.\n")
        digest = hashlib.sha256(contract.read_bytes()).hexdigest()
        trace = self.root / "stages"
        record = f'echo "$NA_STAGE" >> {shlex.quote(str(trace))}'
        clarify = (
            f'test "$(git rev-parse HEAD)" = {self.base} && ! git symbolic-ref -q HEAD && '
            f'test -z "$(git status --porcelain)" && {record} && printf agreed'
        )
        contract_check = (
            f'test "$NA_CLARIFY_CONTRACT" = {shlex.quote(str(contract))} && '
            f'test -s "$NA_CLARIFY_CONTRACT" && test "$NA_CLARIFY_SHA256" = {digest}'
        )
        check = contract_check + " && " + record
        state = self.workflow("--clarify-cmd", clarify, "--clarify-contract", contract,
                              "--design-cmd", check, "--dev-cmd", check + " && " + BUILD,
                              "--test-cmd", check, "--qa-cmd", check, "--review-cmd", contract_check + ' && test "$NA_STAGE" = REVIEW && ' + PASS_REVIEW)
        self.assertEqual(state["status"], "DONE")
        self.assertEqual(trace.read_text().splitlines(), ["CLARIFY", "DESIGN", "BUILD", "TEST", "QA"])
        self.assertEqual(state["policy"]["clarify_sha256"], digest)
        cp = self.checkpoints(state)["CLARIFY"]
        self.assertEqual((cp["commit_sha"], cp["input_sha"], cp["exit_code"]), (self.base, self.base, 0))
        self.assertEqual(cp["stdout_sha256"], hashlib.sha256(b"agreed").hexdigest())
        self.assertFalse(self.lessons.exists())

    def test_failed_clarify_blocks_design_and_resume_requires_gate(self):
        design = self.root / "design"
        cmd = f"touch {shlex.quote(str(design))}"
        failed = self.workflow("--clarify-cmd", "printf unclear && exit 7", "--design-cmd", cmd,
                               expected=runner.EXIT_FAILED)
        self.assertEqual(failed["status"], "FAILED")
        self.assertFalse(design.exists())
        checkpoints = self.checkpoints(failed)
        self.assertNotIn("DESIGN", checkpoints)
        cp = checkpoints["CLARIFY"]
        self.assertEqual((cp["exit_code"], cp["commit_sha"]), (7, self.base))
        self.assertEqual(cp["stdout_sha256"], hashlib.sha256(b"unclear").hexdigest())
        self.assert_lesson(failed, "CLARIFY")
        resume = ("--resume", failed["run_id"], "--design-cmd", cmd)
        self.assertIn("clarify", self.workflow(*resume, expected=runner.EXIT_USAGE)["error"])
        consult = f'test "$NA_LESSONS_PATH" = {shlex.quote(str(self.lessons))} && grep -q unclear "$NA_LESSONS_PATH"'
        done = self.workflow(*resume, "--clarify-cmd", consult, "--test-cmd", consult)
        self.assertEqual(done["status"], "DONE")
        self.assertTrue(design.is_file())
        self.assertEqual(len(self.lessons.read_text().splitlines()), 1)

    def test_contract_rejects_missing_empty_directory_and_symlink(self):
        empty = self.root / "empty"
        empty.touch()
        link = self.root / "link"
        link.symlink_to(self.repo / "README.md")
        for path in (self.root / "missing", empty, self.repo, link):
            with self.subTest(path=path):
                state = self.workflow("--clarify-contract", path, expected=runner.EXIT_USAGE)
                self.assertIn("clarify-contract", state["error"])
        self.assertFalse(self.lessons.exists())

    def test_contract_only_config_pins_digest_across_resume(self):
        contract = self.root / "scope"
        contract.write_text("original")
        path = self.root / "workflow.toml"
        path.write_text(f'clarify_contract = "{contract}"\n')
        failed = self.workflow("--config", path, "--test-cmd", "exit 2", expected=runner.EXIT_FAILED)
        self.assertNotIn("CLARIFY", self.checkpoints(failed))
        self.assert_lesson(failed, "TEST")
        contract.write_text("changed")
        resume = ("--resume", failed["run_id"])
        self.assertIn("clarify-contract", self.workflow(*resume, expected=runner.EXIT_USAGE)["error"])
        contract.write_text("original")
        done = self.workflow(*resume, "--test-cmd", 'test -s "$NA_CLARIFY_CONTRACT" && test -s "$NA_LESSONS_PATH"')
        self.assertEqual(done["status"], "DONE")

    def test_parallel_lesson_names_failing_module(self):
        state = self.workflow("--module", "one", "--module", "two",
                              "--dev-cmd", 'if test "$NA_MODULE" = one; then exit 9; fi; ' + BUILD,
                              expected=runner.EXIT_FAILED)
        self.assertIn("BUILD:one exited 9", state["error"])
        self.assert_lesson(state, "BUILD:one")
        self.assertEqual(len(self.lessons.read_text().splitlines()), 1)

    def test_breaker_then_rollback_appends_once_each(self):
        tripped = self.workflow("--clarify-cmd", "true", "--design-cmd", "true",
                                "--max-iterations", "1", expected=runner.EXIT_CIRCUIT_BREAKER)
        self.assertEqual(tripped["status"], "TRIPPED_MAX_ITERATIONS")
        self.assert_lesson(tripped, "DESIGN")
        rolled = self.workflow("--resume", tripped["run_id"], "--max-iterations", "0",
                               "--design-cmd", "true", "--deploy-check-cmd", "exit 1",
                               expected=runner.EXIT_ROLLED_BACK)
        self.assertEqual(rolled["status"], "ROLLED_BACK")
        self.assertEqual(len(self.lessons.read_text().splitlines()), 2)
        self.assert_lesson(tripped, "DESIGN", 0)
        self.assert_lesson(rolled, "RELEASE")

    def test_lessons_symlinks_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "lessons.jsonl"
        target.write_text("untouched")
        self.lessons.parent.symlink_to(outside)
        self.workflow("--clarify-cmd", "exit 1", expected=runner.EXIT_USAGE)
        self.assertEqual(list(outside.iterdir()), [target])
        self.lessons.parent.unlink()
        self.lessons.parent.mkdir()
        self.lessons.symlink_to(target)
        state = self.workflow("--clarify-cmd", 'test -z "$NA_LESSONS_PATH" && exit 7', expected=runner.EXIT_FAILED)
        self.assertIn("exited 7", state["error"])
        self.assertEqual(target.read_text(), "untouched")
        self.assertTrue(self.lessons.is_symlink())

    def test_unmount_purges_lessons_and_state(self):
        mount = [sys.executable, str(SCRIPTS / "workflow_mount.py")]
        subprocess.run([*mount, "mount", "--workspace", self.repo, "--clients", "codex"],
                       check=True, capture_output=True, timeout=10)
        failed = self.workflow("--clarify-cmd", "exit 1", expected=runner.EXIT_FAILED)
        self.assert_lesson(failed, "CLARIFY")
        subprocess.run([*mount, "unmount", "--workspace", self.repo, "--purge-state"],
                       check=True, capture_output=True, timeout=10)
        self.assertFalse(self.lessons.parent.exists())
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo), b"")

    def test_builtin_formulas_and_precedence(self):
        for name in ("feature", "bugfix", "refactor"):
            with self.subTest(name=name):
                defaults = config.load_config(formula=name)
                state = self.workflow("--formula", name, "--clarify-cmd", "exit 1", expected=runner.EXIT_FAILED)
                self.assertEqual(state["mode"], "standard")
                for key in ("step_timeout_seconds", "max_wall_seconds", "max_iterations"):
                    self.assertGreater(defaults[key], 0)
                    self.assertEqual(state["limits"][key], defaults[key])
        path = self.root / "workflow.toml"
        path.write_text('[defaults]\nmax_wall_seconds = 321\nclarify_cmd = "exit 8"\n'
                        '[presets.ci]\nstep_timeout_seconds = 31\nmax_iterations = 22\n')
        state = self.workflow("--formula", "feature", "--config", path, "--preset", "ci",
                              "--max-iterations", "17", expected=runner.EXIT_FAILED)
        self.assertIn("CLARIFY exited 8", state["error"])
        limits = state["limits"]
        self.assertEqual((limits["max_wall_seconds"], limits["step_timeout_seconds"], limits["max_iterations"]),
                         (321, 31, 17))

    def test_explicit_formula_and_invalid_names(self):
        path = self.root / "local.toml"
        path.write_text('[defaults]\nmax_iterations = 13\n')
        self.assertEqual(config.load_config(formula=path), {"max_iterations": 13})
        for invalid in ("missing", "../formulas/feature", "feature/../bugfix", self.root / "missing.toml"):
            with self.subTest(formula=invalid):
                proc = subprocess.run([sys.executable, runner.__file__, "--formula", invalid],
                                      text=True, capture_output=True, timeout=10)
                self.assertEqual(proc.returncode, runner.EXIT_USAGE)
                self.assertIn("formula", proc.stderr.splitlines()[-1])
