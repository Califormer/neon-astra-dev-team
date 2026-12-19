"""Fixture provider protocols, real runner integration and release invariants."""
import decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from test_helpers import setUpModule

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import workflow_runner as runner
from na_core import config, guards, version
from na_core.verdict_parser import _parse_json_object
from na_core.adapters import CLAUDE, GEMINI, REGISTRY, for_command


def stream(*objects):
    return "\n".join(map(json.dumps, objects))


INIT = dict(type="init", session_id="review", model="g")
TOOL = dict(type="tool_result", output="PASS", verdict="PASS")
SUCCESS = dict(type="result", status="success", stats=dict(total_tokens=19, duration_ms=42,
                                                         models={"g": dict(total_tokens=19)}))
RESULT = dict(type="result", subtype="success", result="done", session_id="build",
              usage=dict(input_tokens=4, output_tokens=3, cache_read_input_tokens=2),
              total_cost_usd=0.03)


def message(text):
    return dict(type="message", role="assistant", content=text, delta=True)


class MultiCli(unittest.TestCase):
    def test_registry_and_config(self):
        self.assertEqual(tuple(REGISTRY), ("codex", "claude", "gemini", "shell"))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.toml"
            path.write_text('[defaults]\nbuilder_adapter="claude"\nreviewer_adapter="gemini"')
            self.assertEqual(config.load_config(path), dict(builder_adapter="claude", reviewer_adapter="gemini"))
            path.write_text('builder_adapter="other"')
            with self.assertRaises(ValueError):
                config.load_config(path)
        for adapter in CLAUDE, GEMINI:
            cmd = adapter.build_command("a; b", review=True)
            self.assertIs(for_command(cmd), adapter)
            self.assertEqual(adapter.plan(cmd).argv[-1], "a; b")
            self.assertIn("plan", cmd)
            self.assertIn("stream-json", cmd)

    def test_conflicts(self):
        for kwargs in (dict(builder_adapter="claude", dev_cmd="true"),
                       dict(reviewer_adapter="gemini", review_cmd="true"),
                       dict(builder_adapter="shell", codex_dev_prompt="task"),
                       dict(reviewer_adapter="claude", codex_review_prompt="task"),
                       dict(builder_adapter="codex", dev_cmd="true")):
            rc, state = runner.run_workflow(ROOT, **kwargs)
            self.assertEqual(rc, runner.EXIT_USAGE)
            self.assertIn("conflicts", state["error"])
        with self.assertRaises(ValueError):
            config.load_config(cli=dict(builder_adapter="gemini", codex_model="unused"))

    def test_claude_final_and_usage(self):
        init = dict(type="system", subtype="init", model="c", session_id="build")
        tool = dict(type="user", message={"content": [{"type": "tool_result", "content": "PASS"}]})
        data = stream(init, tool, RESULT)
        e = CLAUDE.stream_evidence(data)
        self.assertEqual((e.model, e.session_id, e.assistant_text), ("c", "build", "done"))
        self.assertEqual(CLAUDE.usage(RESULT).tokens, 9)
        self.assertEqual(CLAUDE.usage(RESULT).cost_usd, decimal.Decimal("0.03"))
        for bad in (stream(init, tool), data + "\n" + stream(RESULT), stream(dict(RESULT, is_error=True)),
                    stream(init, dict(RESULT, session_id="other")), stream(dict(RESULT, stream="stderr")),
                    stream(dict(RESULT, subtype="error_max_turns")), '{"type":"result","type":"result"}'):
            self.assertFalse(CLAUDE.stream_evidence(bad).valid)

    def test_precise_aggregate_billing(self):
        stats = dict(provider=CLAUDE)
        self.assertTrue(_parse_json_object('{"type":"assistant","message":{"usage":{"input_tokens":4}}}', stats))
        self.assertTrue(_parse_json_object(
            '{"type":"result","usage":{"input_tokens":4},"total_cost_usd":0.100000000000000001}', stats))
        self.assertEqual(stats["tokens"], 4)
        self.assertEqual(stats["cost_usd"], decimal.Decimal("0.100000000000000001"))

    def test_gemini_json_and_deltas(self):
        data = stream(INIT, message("BLOCKED"), TOOL, message("PA"), message("SS"), SUCCESS)
        e = GEMINI.stream_evidence(data)
        self.assertEqual((e.model, e.session_id, e.assistant_text), ("g", "review", "PASS"))
        self.assertEqual(GEMINI.usage(SUCCESS).tokens, 19)
        single = dict(response="PASS", stats={"models": {"g": {"tokens": {"total": 8}}}})
        self.assertEqual(GEMINI.usage(single).tokens, 8)
        e = GEMINI.stream_evidence(json.dumps(single, indent=2))
        self.assertEqual((e.model, e.session_id, e.assistant_text), (None, None, "PASS"))
        self.assertEqual(guards.extract_actor_provenance("", evidence=e)["trust"], "none")
        for bad in (stream(INIT, TOOL, SUCCESS), stream(INIT, message("PASS"), TOOL, SUCCESS),
                    stream(INIT, message("PASS")), stream(INIT, message("PASS"), dict(SUCCESS, status="error")),
                    stream(dict(single, error={"code": 1})), stream(dict(single, role="tool"))):
            self.assertFalse(GEMINI.stream_evidence(bad).valid)

    def workflow(self, answer, **options):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runner._init_temp_git_repo(root / "repo")
        for name, body in (
            ("claude", "echo ok > change && git add change && git commit -qm change || exit 1\n"
                       + "echo '" + stream(RESULT) + "'"),
            ("gemini", "echo PASS >&2\ncat <<'END'\n" +
                       stream(INIT, TOOL, message(answer), SUCCESS) + "\nEND"),
        ):
            exe = root / name
            exe.write_text("#!/bin/sh\n" + body + "\n")
            exe.chmod(0o755)
        with patch.dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"]):
            return runner.run_workflow(root / "repo", builder_adapter="claude", reviewer_adapter="gemini",
                                       query="implement", test_cmd="test -f change", **options)

    def test_fixture_pipeline(self):
        rc, state = self.workflow("PASS", require_structured_verdict=False)
        self.assertEqual(rc, 0, state.get("error"))
        self.assertEqual(state["usage"]["tokens"], 28)
        self.assertEqual(state["usage"]["cost_usd"], 0.03)
        for p in state["policy"]["stage_provenance"].values():
            self.assertEqual(p["trust"], "unverified_cli_json")
            self.assertFalse(guards.verified_actor(p))
        for text in ("pending", "BLOCKED"):
            rc, state = self.workflow(text)
            self.assertNotEqual(rc, 0)
            self.assertIn("rejected candidate", state["error"])
        self.assertIn("unverified builder", self.workflow("PASS", require_verified_provenance=True)[1]["error"])
        self.assertIn("TRIPPED", self.workflow("PASS", max_tokens=20)[1]["status"])

    def test_structured_provider_review(self):
        answer = json.dumps(dict(verdict="PASS", reason_codes=[], findings=[], summary="ok"))
        rc, state = self.workflow(answer, require_structured_verdict=True)
        self.assertEqual(rc, 0, state.get("error"))
        rc, state = self.workflow("PASS", require_structured_verdict=True)
        self.assertNotEqual(rc, 0)
        self.assertIn("structured", state["error"])

    def test_release_candidate(self):
        manifest = json.loads((ROOT / "manifest.json").read_text())
        project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
        self.assertEqual((version.VERSION, version.SCHEMA_VERSION), ("5.1.1-rc.1", "5.0"))
        self.assertEqual((manifest["version"], manifest["schema_version"]), ("5.1.1-rc.1", "5.0"))
        self.assertEqual(manifest["maturity_tier"], "rc")
        self.assertEqual(manifest["lifecycle_stage"], "release-candidate")
        self.assertEqual(project["version"], version.VERSION)
        self.assertEqual(project["dependencies"], [])
        for doc in ("SKILL.md", "README.md", "README.zh-CN.md", "references/stage-contracts.md",
                    "references/stage-contracts.zh-CN.md", "CHANGELOG.md", "CHANGELOG.zh-CN.md"):
            self.assertIn(version.VERSION, (ROOT / doc).read_text()[:600])
