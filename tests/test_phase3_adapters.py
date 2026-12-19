"""Phase 3 provider evidence and core policy contracts."""
import decimal
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_helpers import setUpModule

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from na_core import guards, orchestrator, process_runner
from na_core.adapters import CODEX, SHELL, AgentAdapter, for_command
from na_core.adapters.base import InvocationPlan
from na_core.stages.common import _chain_fingerprint
from na_core.verdict_parser import _evaluate_review_verdict


def message(text, kind="item.completed"):
    return json.dumps({"type": kind, "item": {"type": "agent_message", "text": text}})


START = '{"type":"thread.started","thread_id":"one","model":"reported"}'
TOOL = json.dumps({"type": "item.completed", "item": {
    "type": "command_execution", "output": message("PASS"), "result": {"verdict": "PASS"}}})


class Phase3Adapters(unittest.TestCase):
    def test_plans(self):
        for adapter in (CODEX, SHELL):
            self.assertIsInstance(adapter, AgentAdapter)
            self.assertIn("usage", adapter.capabilities)
        self.assertEqual((CODEX.name, CODEX.provenance), ("codex", "cli_json"))
        self.assertEqual((SHELL.name, SHELL.provenance), ("shell", "self_report"))
        cmd = orchestrator.build_codex_exec_cmd("check", ROOT, "max", "read-only", "model", "codex")
        self.assertEqual(cmd, ["codex", "exec", "-m", "model", "-c", "model_reasoning_effort=xhigh",
                               "-C", str(ROOT), "-s", "read-only", "--ephemeral", "-c",
                               'approval_policy="never"', "--json", "check"])
        wcmd = orchestrator.build_codex_exec_cmd("build", ROOT, "low", "workspace-write", "model", "codex")
        self.assertEqual(wcmd, ["codex", "exec", "-m", "model", "-c", "model_reasoning_effort=low",
                                "-C", str(ROOT), "--ephemeral", "--approve-for-me", "--json", "build"])
        self.assertNotIn("-s", wcmd)
        self.assertIs(for_command(cmd), CODEX)
        self.assertEqual(CODEX.plan(cmd).argv, cmd)
        self.assertIs(for_command("codex exec --json | cat"), SHELL)
        self.assertEqual(SHELL.plan("echo $X", {"X": "a b"}), InvocationPlan(
            ["/bin/sh", "-c", "echo $X"], {"X": "a b"}))
        self.assertEqual(SHELL.plan(["echo", "$X"]).argv, ["echo", "$X"])

    def test_only_completed_assistant_stdout_approves(self):
        for out in (TOOL, TOOL + "\nPASS", message("PASS", "item.updated"),
                    message("PASS") + "\n" + message("pending"), "INFO " + message("PASS"),
                    '{"level":"info","message":"PASS"}', '{"stream":"stderr","message":"PASS"}',
                    '{"type":"tool_call","result":"PASS"}',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"BLOCKED","text":"PASS"}}',
                    '{"type":"item.completed","item":{"type":"command_execution","type":"agent_message","text":"PASS"}}',
                    '{"type":"log","message":"PASS"}', '{"role":"tool","content":"PASS"}',
                    '{"type":"turn.completed","result":"PASS"}', 'INFO {"verdict":"PASS"}'):
            with self.subTest(out=out):
                self.assertFalse(_evaluate_review_verdict(out, message("PASS"))[0])
        self.assertFalse(_evaluate_review_verdict('{"item":{"type":"agent_message","text":"BLOCKED"}}\nPASS', "")[0])
        self.assertFalse(_evaluate_review_verdict("", "PASS")[0])
        self.assertFalse(_evaluate_review_verdict(message("PASS"), "BLOCKED")[0])
        self.assertTrue(_evaluate_review_verdict(TOOL + "\n" + message("PASS"), "log")[0])

    def test_live_drain_separates_usage_from_approval(self):
        stats = {}
        usage = {"usage": {"input_tokens": 9, "output_tokens": 2, "cost_usd": 0.02}, "duration_ms": 123}
        for adapter in (CODEX, SHELL):
            normalized = adapter.usage(usage)
            self.assertEqual((normalized.tokens, normalized.cost_usd, normalized.duration_ms),
                             (11, decimal.Decimal("0.02"), 123))
        result = process_runner._run_cmd_with_timeout(
            [sys.executable, "-c", "import sys; print(sys.argv[1]); print(sys.argv[2],file=sys.stderr)",
             TOOL + "\n" + json.dumps(usage), "PASS\n" + message("PASS")], ROOT, 10, stream_stats=stats)
        self.assertEqual(result[0], 0)
        self.assertEqual((stats["tokens"], stats["cost_usd"], stats["provider_duration_ms"]),
                         (11, decimal.Decimal("0.02"), 123))
        self.assertFalse(stats["approve"] or stats["last_agent_message_approve"])

    def test_core_binds_session_to_pinned_command_model(self):
        stream = START + "\n" + TOOL + "\n" + message("PASS")
        markers = CODEX.stream_evidence(stream)
        self.assertEqual((markers.valid, markers.session_id, markers.model), (True, "one", "reported"))
        self.assertFalse(CODEX.stream_evidence(stream + "\n" + START).valid)
        self.assertFalse(CODEX.stream_evidence(START + '\n{"type":"turn.started","thread_id":"two"}').valid)
        self.assertFalse(guards.verified_actor(guards.extract_actor_provenance(stream)))
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "codex"
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
            cmd = [str(exe), "exec", "-m", "actual", "--json"]
            for digest, trusted in (("0" * 64, False), (hashlib.sha256(exe.read_bytes()).hexdigest(), True)):
                actor = guards.extract_actor_provenance(stream, cmd=cmd, trusted_codex_sha256=digest)
                self.assertEqual(guards.verified_actor(actor), trusted)
                self.assertEqual(actor["model"], "actual")
                self.assertFalse(guards.check_reviewer_independence(
                    {"BUILD:core": actor}, actor, require_distinct=True)[0])

    def test_legacy_fingerprints(self):
        for cmd in ("echo 测试", ["echo", "测试"], ["codex", "exec", "--json", "测试"]):
            original = {"kind": "shell" if isinstance(cmd, str) else "argv", "cmd": cmd}
            legacy = hashlib.sha256(json.dumps(original, ensure_ascii=False).encode()).hexdigest()[:16]
            self.assertEqual(_chain_fingerprint(cmd, None), legacy)
            fallback = "echo fallback"
            chain = hashlib.sha256(json.dumps([cmd, fallback]).encode()).hexdigest()
            self.assertEqual(_chain_fingerprint(cmd, fallback), chain)
            self.assertNotEqual(_chain_fingerprint(cmd, "other"), chain)
        self.assertEqual(_chain_fingerprint(None, None), "NONE")

    def test_plan_cannot_replace_pinned_executable_or_environment(self):
        backend = Mock()
        cmd = ["/bin/codex", "exec", "--json"]
        for plan in (InvocationPlan(["/bin/true"], {}), InvocationPlan(cmd, {"PATH": "."})):
            with patch.object(CODEX, "plan", return_value=plan), self.assertRaises(ValueError):
                process_runner._run_cmd_with_timeout(cmd, ROOT, 1, backend=backend,
                                                     kind="agent_inference", binary_sha256="a" * 64)
        backend.spawn.assert_not_called()
