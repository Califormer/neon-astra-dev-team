"""v4.2.0 parameterized E2E combination matrix, file_claims enforcement, and reviewer-independence tests."""

from __future__ import annotations

import json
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
from na_core import guards, ledger  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    require_local_git_config()
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.name", "Matrix Test")
    _git(path, "config", "user.email", "matrix@example.com")
    (path / "app.py").write_text("# EVOLVE-BLOCK-START\ndef score_value(): return 1.0\n# EVOLVE-BLOCK-END\n", encoding="utf-8")
    (path / "evaluator.py").write_text(
        "import importlib.util\n"
        "from pathlib import Path\n"
        "def evaluate(p):\n"
        "    spec = importlib.util.spec_from_file_location('m', str(Path(p).resolve()))\n"
        "    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        "    return {'combined_score': float(mod.score_value())}\n",
        encoding="utf-8",
    )
    (path / "test_app.py").write_text("import app\nassert app.score_value() >= 1.0\n", encoding="utf-8")
    _git(path, "add", "app.py", "evaluator.py", "test_app.py")
    _git(path, "commit", "-m", "initial")
    return path


def _py_cmd(code: str) -> list[str]:
    return [sys.executable, "-B", "-c", code]


class TestV42MatrixAndGuards(unittest.TestCase):
    def test_parameterized_happy_and_failure_matrix(self) -> None:
        cases = [
            "design_single_pass",
            "design_multi_module_qa_pass",
            "resume_after_test_fail",
            "test_cmd_false_blocked",
            "missing_test_cmd_rejected",
            "allow_untested_promote_passes",
            "test_mutates_file_blocked",
            "qa_extra_commit_blocked",
            "ambiguous_review_blocked",
            "empty_review_blocked",
        ]
        for case in cases:
            with self.subTest(case=case):
                with tempfile.TemporaryDirectory(prefix=f"na-v42-{case}-") as tmp:
                    repo = _init_repo(Path(tmp) / "repo")
                    design_commit = _py_cmd(
                        "import pathlib, subprocess; "
                        "pathlib.Path('DESIGN.md').write_text('# Design\\n', encoding='utf-8'); "
                        "subprocess.run(['git','add','DESIGN.md'], check=True); "
                        "subprocess.run(['git','commit','-m','design'], check=True)"
                    )
                    dev_commit = _py_cmd(
                        "import os, pathlib, subprocess; "
                        "m = os.environ['NA_MODULE']; "
                        "pathlib.Path(f'{m}.txt').write_text(f'ok {m}\\n', encoding='utf-8'); "
                        "subprocess.run(['git','add', f'{m}.txt'], check=True); "
                        "subprocess.run(['git','commit','-m', f'feat {m}'], check=True)"
                    )
                    pass_review = PASS_REVIEW
                    pass_test = _py_cmd("print('ok')")

                    if case == "design_single_pass":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            design_cmd=design_commit, dev_cmd=dev_commit,
                            test_cmd=pass_test, review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_OK, msg=st)
                        self.assertEqual(st["status"], "DONE")
                        self.assertTrue((repo / "DESIGN.md").is_file())
                        self.assertTrue((repo / "core.txt").is_file())

                    elif case == "design_multi_module_qa_pass":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["api", "worker"],
                            design_cmd=design_commit, dev_cmd=dev_commit,
                            test_cmd=pass_test, qa_cmd=pass_test, review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_OK, msg=st)
                        self.assertEqual(st["status"], "DONE")
                        self.assertTrue((repo / "api.txt").is_file())
                        self.assertTrue((repo / "worker.txt").is_file())

                    elif case == "resume_after_test_fail":
                        rc1, st1 = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            design_cmd=design_commit, dev_cmd=dev_commit,
                            test_cmd=_py_cmd("import sys; sys.exit(1)"),
                            review_cmd=pass_review,
                        )
                        self.assertEqual(rc1, runner.EXIT_FAILED)
                        rc2, st2 = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            design_cmd=design_commit, dev_cmd=dev_commit,
                            test_cmd=pass_test, review_cmd=pass_review,
                            resume_run_id=st1["run_id"],
                        )
                        self.assertEqual(rc2, runner.EXIT_OK, msg=st2)
                        self.assertEqual(st2["status"], "DONE")

                    elif case == "test_cmd_false_blocked":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, test_cmd=_py_cmd("import sys; sys.exit(1)"),
                            review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_FAILED)
                        self.assertEqual(st["status"], "FAILED")

                    elif case == "missing_test_cmd_rejected":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_USAGE)

                    elif case == "allow_untested_promote_passes":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, review_cmd=pass_review,
                            allow_untested_promote=True,
                        )
                        self.assertEqual(rc, runner.EXIT_OK, msg=st)
                        self.assertEqual(st["status"], "DONE")

                    elif case == "test_mutates_file_blocked":
                        mutate_file = _py_cmd("import pathlib; pathlib.Path('app.py').write_text('dirty\\n')")
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, test_cmd=mutate_file, review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_FAILED)
                        self.assertIn("mutated", st["error"])

                    elif case == "qa_extra_commit_blocked":
                        mutate_commit = _py_cmd(
                            "import pathlib, subprocess; "
                            "pathlib.Path('sneaky.txt').write_text('x\\n'); "
                            "subprocess.run(['git','add','sneaky.txt'], check=True); "
                            "subprocess.run(['git','commit','-m','sneaky'], check=True)"
                        )
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, test_cmd=pass_test,
                            qa_cmd=mutate_commit, review_cmd=pass_review,
                        )
                        self.assertEqual(rc, runner.EXIT_FAILED)
                        self.assertIn("mutated", st["error"])

                    elif case == "ambiguous_review_blocked":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, test_cmd=pass_test,
                            review_cmd=_py_cmd("print('VERDICT: PASS\\nVERDICT: BLOCKED')"),
                        )
                        self.assertEqual(rc, runner.EXIT_FAILED)

                    elif case == "empty_review_blocked":
                        rc, st = runner.run_workflow(
                            repo_path=repo, modules=["core"],
                            dev_cmd=dev_commit, test_cmd=pass_test,
                            review_cmd=_py_cmd("pass"),
                        )
                        self.assertEqual(rc, runner.EXIT_FAILED)

    def test_file_claims_trespass_blocked_and_strict_enforce_claims(self) -> None:
        with tempfile.TemporaryDirectory(prefix="na-v42-claims-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            db_path = repo / ".neon-astra" / "state.db"
            # Module 'api' claims shared.txt via orchestrator module_claims, then 'worker' modifies shared.txt -> MUST FAIL
            trespass_dev = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('shared.txt').write_text('worker trespass\\n'); "
                "subprocess.run(['git','add','shared.txt'], check=True); "
                "subprocess.run(['git','commit','-m','trespass'], check=True)"
            )
            rc, st = runner.run_workflow(
                repo_path=repo, modules=["worker"],
                module_claims={"api": ["shared.txt"]},
                dev_cmd=trespass_dev,
                test_cmd=_py_cmd("print('ok')"), review_cmd=PASS_REVIEW,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertIn("file_claims violation", st["error"])
            self.assertIn("shared.txt", st["error"])

        # Strict --enforce-claims rejects unclaimed modifications even with zero other modules
        with tempfile.TemporaryDirectory(prefix="na-v42-enforce-claims-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            unclaimed_dev = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('unclaimed.txt').write_text('x\\n'); "
                "subprocess.run(['git','add','unclaimed.txt'], check=True); "
                "subprocess.run(['git','commit','-m','unclaimed'], check=True)"
            )
            rc, st = runner.run_workflow(
                repo_path=repo, modules=["core"],
                dev_cmd=unclaimed_dev, test_cmd=_py_cmd("print('ok')"),
                review_cmd=PASS_REVIEW,
                enforce_claims=True,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertIn("unclaimed path(s)", st["error"])

    def test_reviewer_provenance_blocks_self_review_and_bare_pass(self) -> None:
        # 1. Bare PASS fails under require_distinct_reviewer=True
        with tempfile.TemporaryDirectory(prefix="na-v42-prov-bare-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            dev_cmd = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('a.txt').write_text('1\\n'); "
                "subprocess.run(['git','add','a.txt'], check=True); "
                "subprocess.run(['git','commit','-m','a'], check=True); "
                "print('ACTOR_MODEL: gpt-6.3-astra'); print('ACTOR_SESSION_ID: sess-dev-1')"
            )
            rc, st = runner.run_workflow(
                repo_path=repo, modules=["core"],
                dev_cmd=dev_cmd, test_cmd=_py_cmd("print('ok')"),
                review_cmd=PASS_REVIEW,
                require_distinct_reviewer=True,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertIn("missing reviewer provenance", st["error"])

        # 2. Same model + same session is AUTOMATICALLY blocked even when require_distinct_reviewer=False
        with tempfile.TemporaryDirectory(prefix="na-v42-prov-self-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            dev_cmd = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('a.txt').write_text('1\\n'); "
                "subprocess.run(['git','add','a.txt'], check=True); "
                "subprocess.run(['git','commit','-m','a'], check=True); "
                "print('ACTOR_MODEL: gpt-6.3-astra'); print('ACTOR_SESSION_ID: sess-same')"
            )
            same_rev = _py_cmd(
                "print('ACTOR_MODEL: gpt-6.3-astra'); "
                "print('ACTOR_SESSION_ID: sess-same'); "
                "print('VERDICT: PASS')"
            )
            rc, st = runner.run_workflow(
                repo_path=repo, modules=["core"],
                dev_cmd=dev_cmd, test_cmd=_py_cmd("print('ok')"),
                require_structured_verdict=False, review_cmd=same_rev,
            )
            self.assertEqual(rc, runner.EXIT_FAILED)
            self.assertIn("self-review blocked", st["error"])

        # 3. Distinct Neon reviewer passes under require_distinct_reviewer=True and writes Provenance to PR evidence
        with tempfile.TemporaryDirectory(prefix="na-v42-prov-ok-") as tmp:
            repo = _init_repo(Path(tmp) / "repo")
            dev_cmd = _py_cmd(
                "import pathlib, subprocess; "
                "pathlib.Path('a.txt').write_text('1\\n'); "
                "subprocess.run(['git','add','a.txt'], check=True); "
                "subprocess.run(['git','commit','-m','a'], check=True); "
                "print('ACTOR_MODEL: gpt-6.3-astra'); print('ACTOR_SESSION_ID: sess-dev-1')"
            )
            distinct_rev = _py_cmd(
                "print('ACTOR_MODEL: gemini-4-neon-high'); "
                "print('ACTOR_SESSION_ID: sess-rev-2'); "
                "print('VERDICT: PASS')"
            )
            rc, st = runner.run_workflow(
                repo_path=repo, modules=["core"],
                dev_cmd=dev_cmd, test_cmd=_py_cmd("print('ok')"),
                require_structured_verdict=False, review_cmd=distinct_rev,
                require_distinct_reviewer=True,
            )
            self.assertEqual(rc, runner.EXIT_OK, msg=st)
            self.assertEqual(st["status"], "DONE")
            pr_ev = (repo / ".neon-astra" / f"pr-evidence-{st['run_id']}.md").read_text(encoding="utf-8")
            self.assertIn("Provenance:", pr_ev)
            self.assertIn("gemini-4-neon-high/sess-rev-2", pr_ev)
            self.assertIn("gpt-6.3-astra/sess-dev-1", pr_ev)


if __name__ == "__main__":
    unittest.main()
