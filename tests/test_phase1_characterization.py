"""Contracts for future extraction of shell and Codex adapters."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

from test_helpers import PASS_REVIEW, setUpModule

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import workflow_runner as runner
from na_core import guards


class AdapterContracts(unittest.TestCase):
    def test_codex_stream(self):
        events = [
            {"type": "thread.started", "thread_id": "session-1"},
            {"type": "item.completed", "item": {"type": "command_execution", "output": "BLOCKED"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "PASS"}},
            {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3}},
        ]
        stream = "\n".join(map(json.dumps, events))
        stats = {}
        rc, out, _, timeout, _ = runner._run_cmd_with_timeout(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", stream], ROOT, 10, stream_stats=stats)
        self.assertEqual((rc, timeout, out), (0, False, stream + "\n"))
        self.assertEqual(stats["tokens"], 15)
        self.assertTrue(stats["stdout_agent_approve"])
        self.assertFalse(stats.get("reject"))
        invocation = guards.CodexInvocation(["codex", "exec", "--json"], "/bin/codex", "a" * 64, True, "model")
        actor = guards.extract_actor_provenance(out, invocation=invocation)
        self.assertEqual((actor["session_id"], actor["trust"]), ("session-1", "verified_cli_json"))
        self.assertFalse(guards.verified_actor(guards.extract_actor_provenance(out)))
        for suffix in ("garbage", json.dumps(events[0]), '{"type":"turn.started","thread_id":"other"}'):
            self.assertFalse(guards.valid_protocol(out + suffix))
            self.assertFalse(guards.verified_actor(guards.extract_actor_provenance(out + suffix, invocation=invocation)))

    def test_verdict_conflicts_and_missing_approval(self):
        for out, err, expected in [('{"verdict":"PASS"}', "", True), ("PASS", "BLOCKED", False),
                                   ('{"verdict":"PASS","verdict":"BLOCKED"}', "", False),
                                   ("Review complete", "", False)]:
            self.assertEqual(runner._evaluate_review_verdict(out, err)[0], expected)

    def test_shell_expansion_and_literal_argv(self):
        for cmd, expected in [('printf "%s" "$VALUE" && exit 7', (7, "two words")),
                              (["printf", "%s", "$VALUE"], (0, "$VALUE"))]:
            result = runner._run_cmd_with_timeout(cmd, ROOT, 10, env_extra={"VALUE": "two words"})
            self.assertEqual(result[:2], expected)

    def test_independence(self):
        builders = {"BUILD:core": {"model": "alpha", "session_id": "one"}}
        for model, session, ok in [("beta", "one", False), ("ALPHA", None, False),
                                   ("alpha", "two", True), (None, None, False)]:
            reviewer = {"model": model, "session_id": session}
            self.assertEqual(guards.check_reviewer_independence(builders, reviewer, require_distinct=True)[0], ok)
            self.assertFalse(guards.check_reviewer_independence(builders, reviewer, require_verified=True)[0])

    def test_resume_reuses_verified_candidate_and_retries_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            runner._init_temp_git_repo(repo)
            commands = dict(dev_cmd="echo change >> shared.txt && git commit -qam change",
                            test_cmd="grep change shared.txt")
            rc, first = runner.run_workflow(repo, **commands, review_cmd="echo BLOCKED")
            self.assertEqual(rc, runner.EXIT_FAILED)
            rc, final = runner.run_workflow(repo, **commands, resume_run_id=first["run_id"],
                                            review_cmd='test -f "$NA_VERIFICATION_EVIDENCE_PATH" && ' + PASS_REVIEW)
            self.assertEqual(rc, 0, final.get("error"))
            self.assertEqual(final["promoted_sha"], first["candidate_sha"])
            self.assertEqual(final["resumed_count"], 1)
            for stage in ("BUILD:default", "TEST"):
                self.assertEqual(first["completed_stages"][stage], final["completed_stages"][stage])
