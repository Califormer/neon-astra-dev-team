"""v4.1.0 OpenEvolve adapter, evolve formula, router and E2E workflow_runner tests."""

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

import evolve_adapter  # noqa: E402
import verify_workflow_gate as gate  # noqa: E402
import workflow_runner as runner  # noqa: E402
from na_core import config  # noqa: E402

SEED_PROGRAM = """\
# EVOLVE-BLOCK-START
def score_value() -> float:
    return 1.0
# EVOLVE-BLOCK-END
"""

BETTER_PROGRAM = """\
# EVOLVE-BLOCK-START
def score_value() -> float:
    return 2.5
# EVOLVE-BLOCK-END
"""

WORSE_PROGRAM = """\
# EVOLVE-BLOCK-START
def score_value() -> float:
    return 0.5
# EVOLVE-BLOCK-END
"""

EVALUATOR_SRC = """\
import importlib.util
from pathlib import Path

def evaluate(program_path: str) -> dict:
    spec = importlib.util.spec_from_file_location("cand_mod", str(Path(program_path).resolve()))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    val = float(mod.score_value())
    return {"combined_score": val, "raw": val}
"""


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def _make_stub_openevolve(bin_dir: Path, emit_source: str) -> Path:
    stub = bin_dir / "fake-openevolve-run"
    stub.write_text(
        f"""#!{sys.executable}
import argparse, pathlib
p = argparse.ArgumentParser()
p.add_argument("program")
p.add_argument("evaluator")
p.add_argument("--output", required=True)
p.add_argument("--iterations", default="1")
p.add_argument("--provider", default=None)
p.add_argument("--profile", default=None)
p.add_argument("--config", default=None)
args = p.parse_args()
best_dir = pathlib.Path(args.output) / "best"
best_dir.mkdir(parents=True, exist_ok=True)
(best_dir / "best_program.py").write_text({emit_source!r}, encoding="utf-8")
""",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return stub


class TestV41OpenEvolve(unittest.TestCase):
    def setUp(self) -> None:
        require_local_git_config()
        self._tmp = tempfile.TemporaryDirectory(prefix="na-v41-evolve-")
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / "kernel.py").write_text(SEED_PROGRAM, encoding="utf-8")
        (self.repo / "evaluator.py").write_text(EVALUATOR_SRC, encoding="utf-8")
        (self.repo / "test_kernel.py").write_text(
            "import kernel\nassert kernel.score_value() >= 1.0\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "kernel.py", "evaluator.py", "test_kernel.py")
        _git(self.repo, "commit", "-m", "init seed")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_evolve_formula_and_router(self) -> None:
        opts = config.load_config(formula="evolve")
        self.assertEqual(opts["mode"], "optimization_loop")
        self.assertEqual(opts["max_wall_seconds"], 7200)
        self.assertEqual(opts["step_timeout_seconds"], 1800)

        plan = gate.compute_route(task_kind="algorithm", module_count=1, risk="high", evolve=True)
        self.assertEqual(plan["execution_mode"], "optimization_loop")
        self.assertEqual(plan["runner_mode"], "optimization_loop")
        self.assertEqual(plan["recommended_formula"], "evolve")
        self.assertEqual(plan["evolve_mode"], "openevolve-run")
        self.assertEqual(plan["evolve_profile"], "deep")
        self.assertTrue(plan["red_team_required"])

        step_plan = gate.compute_route(task_kind="optimization", module_count=1, risk="medium", interactive_evolve=True)
        self.assertEqual(step_plan["recommended_formula"], "evolve")
        self.assertEqual(step_plan["evolve_mode"], "openevolve-step")
        self.assertEqual(step_plan["evolve_profile"], "daily")

    def test_marker_and_score_validation(self) -> None:
        bad_prog = self.root / "no_markers.py"
        bad_prog.write_text("def score_value(): return 1.0\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            evolve_adapter.validate_evolve_markers(bad_prog)

        unclosed = self.root / "unclosed.py"
        unclosed.write_text("# EVOLVE-BLOCK-START\nx = 1\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            evolve_adapter.validate_evolve_markers(unclosed)

        nan_eval = self.root / "nan_eval.py"
        nan_eval.write_text("def evaluate(p): return {'combined_score': float('nan')}\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            evolve_adapter.evaluate_program(nan_eval, self.repo / "kernel.py")

        bool_eval = self.root / "bool_eval.py"
        bool_eval.write_text("def evaluate(p): return {'combined_score': True}\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            evolve_adapter.evaluate_program(bool_eval, self.repo / "kernel.py")

    def test_symlink_rejection(self) -> None:
        sym = self.root / "sym_prog.py"
        sym.symlink_to(self.repo / "kernel.py")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "evolve_adapter.py"), "baseline",
             "--program", str(sym), "--evaluator", str(self.repo / "evaluator.py")],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("symlink", proc.stderr)

    def test_no_improvement_rejects_without_mutation(self) -> None:
        stub = _make_stub_openevolve(self.root, WORSE_PROGRAM)
        state_file = self.root / "state.json"
        rc = evolve_adapter.main([
            "baseline", "--program", str(self.repo / "kernel.py"),
            "--evaluator", str(self.repo / "evaluator.py"),
            "--state-file", str(state_file),
        ])
        self.assertEqual(rc, 0)

        rc = evolve_adapter.main([
            "run", "--program", str(self.repo / "kernel.py"),
            "--evaluator", str(self.repo / "evaluator.py"),
            "--openevolve-bin", str(stub),
            "--state-file", str(state_file),
        ])
        self.assertEqual(rc, 1)
        self.assertEqual((self.repo / "kernel.py").read_text(encoding="utf-8"), SEED_PROGRAM)

    def test_evaluator_tampering_blocks_verify(self) -> None:
        state_file = self.root / "state.json"
        rc = evolve_adapter.main([
            "baseline", "--program", str(self.repo / "kernel.py"),
            "--evaluator", str(self.repo / "evaluator.py"),
            "--state-file", str(state_file),
        ])
        self.assertEqual(rc, 0)
        (self.repo / "kernel.py").write_text(BETTER_PROGRAM, encoding="utf-8")
        (self.repo / "evaluator.py").write_text(EVALUATOR_SRC + "\n# tampered\n", encoding="utf-8")
        rc = evolve_adapter.main([
            "verify", "--program", str(self.repo / "kernel.py"),
            "--evaluator", str(self.repo / "evaluator.py"),
            "--state-file", str(state_file),
        ])
        self.assertEqual(rc, 1)

    def test_e2e_workflow_runner_with_evolve_formula_and_pr_evidence(self) -> None:
        stub = _make_stub_openevolve(self.root, BETTER_PROGRAM)
        adapter = str(SCRIPTS_DIR / "evolve_adapter.py")
        py = sys.executable
        rc, state = runner.run_workflow(
            repo_path=self.repo,
            mode="optimization_loop",
            modules=["kernel"],
            design_cmd=f"{py} {adapter} baseline --program kernel.py --evaluator evaluator.py",
            dev_cmd=f"{py} {adapter} run --program kernel.py --evaluator evaluator.py --openevolve-bin {stub} --iterations 3 --commit",
            test_cmd=f"{py} -B test_kernel.py",
            qa_cmd=f"{py} {adapter} verify --program kernel.py --evaluator evaluator.py",
            review_cmd=PASS_REVIEW,
        )
        self.assertEqual(rc, runner.EXIT_OK, msg=json.dumps(state, indent=2))
        self.assertEqual(state["status"], "DONE")
        self.assertIn("2.5", (self.repo / "kernel.py").read_text(encoding="utf-8"))

        pr_ev = self.repo / ".neon-astra" / f"pr-evidence-{state['run_id']}.md"
        self.assertTrue(pr_ev.is_file())
        ev_text = pr_ev.read_text(encoding="utf-8")
        self.assertIn("OpenEvolve: baseline=1 -> best=2.5 (delta=+1.5", ev_text)


if __name__ == "__main__":
    unittest.main()
