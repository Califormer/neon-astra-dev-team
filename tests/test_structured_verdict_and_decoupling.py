"""Release candidate review contracts and orchestration boundaries."""
import ast
import graphlib
import io
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_helpers import PASS_REVIEW, setUpModule

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import workflow_runner as runner
from na_core import config, orchestrator, run_bootstrap, stage_attempt, stage_pipeline, verdict_legacy, verdict_parser, workflow_context
from na_core.adapters import CLAUDE, CODEX, GEMINI

BUILD = "echo ok > change && git add change && git commit -qm change"
PASS = dict(verdict="PASS", reason_codes=[], findings=[], summary="Checks passed")
RAW = json.dumps(PASS)
FENCED = f"```json\n{json.dumps(PASS, indent=2)}\n```"


def message(text):
    return json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=text)))


class VerdictContract(unittest.TestCase):
    def test_structured(self):
        for text in [RAW, FENCED, message(RAW), message("working") + "\n" + message(FENCED)]:
            with self.subTest(text=text):
                self.assertTrue(verdict_parser._evaluate_review_verdict(text, "", True)[0])
        with patch.object(verdict_parser, "_inspect_text_stream", side_effect=AssertionError("legacy scan")):
            for text in (RAW, FENCED):
                self.assertEqual(verdict_parser._evaluate_review_verdict(text, ""), (True, "PASS"))
        for adapter in (CODEX, CLAUDE, GEMINI):
            for key in PASS:
                self.assertIn(key, adapter.review_prompt)

    def test_rejections_win(self):
        for verdict in ["BLOCKED", "REJECTED", "FAIL"]:
            veto = json.dumps(dict(PASS, verdict=verdict))
            nested = json.dumps(dict(PASS, findings=[{"verdict": verdict}]))
            for out, err in [(nested, ""), (veto, ""), (RAW, veto), (FENCED, verdict), (veto + "\n" + RAW, ""),
                             (message(veto) + "\n" + message(RAW), ""), ("PASS\n" + veto, "")]:
                for required in (True, False):
                    self.assertFalse(verdict_parser._evaluate_review_verdict(out, err, required)[0])

    def test_invalid(self):
        for text in [RAW[:-1], RAW + " trailing", FENCED[:-3], RAW.replace("PASS", "PASS maybe"),
                     RAW.replace("PASS", "MAYBE"), RAW.replace("{", '{"verdict":"FAIL",', 1),
                     *(json.dumps(dict(PASS, **{k: v})) for k, v in
                       [("summary", None), ("findings", {}), ("reason_codes", [1]), ("verdict", "LGTM")])]:
            with self.subTest(text=text):
                for required in (True, False):
                    self.assertFalse(verdict_parser._evaluate_review_verdict(text, "", required)[0])
        for text in ["PASS", '{"verdict":"PASS"}', message(RAW) + "\n" + message("PASS"),
                     "INFO " + RAW, json.dumps({"type": "tool_result", "output": RAW})]:
            self.assertFalse(verdict_parser._evaluate_review_verdict(text, RAW, True)[0])

    def test_fallback(self):
        self.assertIs(runner._scan_plain_text_line, verdict_legacy._scan_plain_text_line)
        self.assertEqual(verdict_legacy._scan_plain_text_line.__module__, "na_core.verdict_legacy")
        for text in ["PASS", "LGTM", "Review: APPROVED", '{"verdict":"PASS"}']:
            self.assertTrue(verdict_parser._evaluate_review_verdict(text, "")[0])

    def test_policy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / "repo"
        runner._init_temp_git_repo(repo)
        config = root / "review.toml"
        config.write_text("require_structured_verdict = true\n")

        def run(answer, *flags):
            result = subprocess.run([
                sys.executable, "-B", str(SCRIPTS / "workflow_runner.py"), "--repo", str(repo),
                "--dev-cmd", "echo ok > change && git add change && git commit -qm change",
                "--test-cmd", "test -f change", "--review-cmd", "echo " + shlex.quote(answer), *flags,
            ], text=True, capture_output=True)
            self.assertTrue(result.stdout, result.stderr)
            return result.returncode, json.loads(result.stdout)

        rc, state = run("PASS", "--require-structured-verdict")
        self.assertEqual(rc, runner.EXIT_FAILED, state.get("error"))
        self.assertIn("structured", state["error"])
        resume = ("--resume", state["run_id"])
        with sqlite3.connect(repo / ".neon-astra/state.db") as db:
            policy, = db.execute("SELECT policy_json FROM runs WHERE run_id=?", (state["run_id"],)).fetchone()
            self.assertIs(json.loads(policy)["require_structured_verdict"], True)
            changed = dict(json.loads(policy), require_structured_verdict=False)
            db.execute("UPDATE runs SET policy_json=? WHERE run_id=?", (json.dumps(changed), state["run_id"]))
        rc, altered = run("PASS", *resume)
        self.assertEqual(rc, runner.EXIT_USAGE, altered.get("error"))
        self.assertIn("audit history", altered["error"])
        with sqlite3.connect(repo / ".neon-astra/state.db") as db:
            db.execute("UPDATE runs SET policy_json=? WHERE run_id=?", (policy, state["run_id"]))
        rc, state = run("PASS", *resume, "--no-require-structured-verdict")
        self.assertEqual(rc, runner.EXIT_USAGE)
        self.assertIn("mismatch", state["error"])
        rc, state = run("PASS", *resume)
        self.assertEqual(rc, runner.EXIT_FAILED)
        self.assertIn("structured", state["error"])
        rc, state = run(FENCED, *resume, "--config", str(config))
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))
        self.assertIs(state["policy"]["require_structured_verdict"], True)
        repo = root / "second"
        runner._init_temp_git_repo(repo)
        rc, state = run(RAW, "--require-structured-verdict")
        self.assertEqual(rc, runner.EXIT_OK, state.get("error"))

    def test_default_and_starter_are_strict(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        starter = root / "starter.toml"
        config.write_starter(starter)
        self.assertNotIn("require_structured_verdict = false", starter.read_text())
        for i, flags in enumerate(([], ["--config", starter])):
            repo = root / str(i)
            runner._init_temp_git_repo(repo)
            result = self.cli(repo, "echo PASS", *flags)
            self.assertEqual(result.returncode, runner.EXIT_FAILED, result.stderr)
            state = json.loads(result.stdout)
            self.assertIs(state["policy"]["require_structured_verdict"], True)
            self.assertIn("structured", state["error"])
            with runner.StateStore(repo / ".neon-astra/state.db", read_only=True) as store:
                detail = store.last_audit_detail(state["run_id"], "REVIEW", "REVIEW_REJECTED")
                self.assertFalse(detail["legacy_verdict_enabled"])
                self.assertFalse(detail["legacy_verdict_fallback_used"])

    def cli(self, repo, review, *flags):
        return subprocess.run([sys.executable, "-B", runner.__file__, "--repo", repo,
                               "--dev-cmd", BUILD, "--test-cmd", "true", "--review-cmd", review, *flags],
                              text=True, capture_output=True)

    def test_alias_warning_and_fallback_telemetry(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        alias = "--allow-legacy-verdict"
        for i, (flag, command, used) in enumerate(((alias, "echo PASS", True),
                                                   ("--no-require-structured-verdict", PASS_REVIEW, False))):
            repo = root / str(i)
            runner._init_temp_git_repo(repo)
            result = self.cli(repo, command, flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("deprecated", result.stderr)
            state = json.loads(result.stdout)
            self.assertIs(state["policy"]["require_structured_verdict"], False)
            with runner.StateStore(repo / ".neon-astra/state.db", read_only=True) as store:
                detail = store.last_audit_detail(state["run_id"], "REVIEW", "STEP_END")
                self.assertIs(detail["legacy_verdict_enabled"], True)
                self.assertIs(detail["legacy_verdict_fallback_used"], used)
        conflict = self.cli(repo, PASS_REVIEW, alias, "--require-structured-verdict")
        self.assertEqual(conflict.returncode, 2)
        self.assertIn("conflicts", conflict.stderr)

    def test_historical_policy_survives_bound_approval(self):
        key = "require_structured_verdict"
        for policy in (None, False, True):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "repo"
                runner._init_temp_git_repo(repo)

                def historical(*args):
                    state = run_bootstrap._new_run(*args)
                    state["policy"].pop("require_review_isolation")
                    if policy is None:
                        state["policy"].pop(key)
                    return state

                # Create each historical shape before the first signed audit binding.
                with patch.object(orchestrator, "_new_run", historical):
                    rc, state = runner.run_workflow(repo, dev_cmd=BUILD, test_cmd="true", protected_branches="main",
                                                    review_cmd=PASS_REVIEW if policy else "echo PASS",
                                                    require_structured_verdict=policy)
                self.assertEqual(rc, runner.EXIT_CIRCUIT_BREAKER, state.get("error"))
                rid = state["run_id"]
                pending = state["policy"]["pending_approval"]
                self.assertIs(pending["policy"].get(key), policy)
                rc, conflict = runner.run_workflow(repo, resume_run_id=rid, require_structured_verdict=not policy)
                self.assertEqual(rc, runner.EXIT_USAGE)
                self.assertIn("mismatch", conflict["error"])
                cid = pending["checkpoint_id"]
                stream = io.StringIO(cid + "\n")
                stream.isatty = lambda: True
                with patch("sys.stdin", stream), patch("sys.stderr", io.StringIO()):
                    rc, resumed = runner.run_workflow(repo, resume_run_id=rid, approve_checkpoint=cid)
                self.assertEqual(rc, runner.EXIT_OK, resumed.get("error"))
                with runner.StateStore(repo / ".neon-astra/state.db", read_only=True) as store:
                    self.assertTrue(store.verify_audit_chain(rid))
                    self.assertEqual(store.last_audit_detail(rid, "APPROVAL", "CHECKPOINT_CONSUMED"), pending)
                    for saved in (store.load_run(rid)["policy"], store.last_audit_detail(rid, "GRAPH", "GRAPH_BOUND")):
                        self.assertEqual(key in saved, policy is not None)
                        self.assertIs(saved.get(key), policy)
                        self.assertNotIn("require_review_isolation", saved)

    def test_module_boundaries(self):
        exports = {
            orchestrator: ("run_workflow", "run_configured", "_execute_run"),
            run_bootstrap: ("_RunInputs", "_InvalidRun", "_TerminalRun", "_ledger_paths", "_hydrate_resume",
                            "_validate_resume_identity", "_new_run", "_resolve_run_target", "_prepare_repository",
                            "_resolve_sandbox", "_bind_policy"),
            stage_attempt: ("_StageAttempt",),
            stage_pipeline: ("_build_and_review", "_recover_rollback", "_validate_run_gates_and_contracts",
                             "_validate_skip_to_release_fingerprints", "_execute_workflow_stages"),
            workflow_context: ("_Workflow",),
        }
        graph = graphlib.TopologicalSorter()
        for module, names in exports.items():
            for name in names:
                self.assertIs(getattr(orchestrator, name), getattr(module, name))
                self.assertEqual(getattr(module, name).__module__, module.__name__)
            source = Path(module.__file__).read_text()
            if module is orchestrator:
                self.assertLess(len(source.splitlines()), 500)
            tree = ast.parse(source)
            for node in tree.body:
                if isinstance(node, ast.ImportFrom) and node.level == 1:
                    graph.add(module.__name__.split(".")[-1], node.module)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 100, node.name)
        tuple(graph.static_order())
