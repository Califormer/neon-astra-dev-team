#!/usr/bin/env python3
"""Unit tests for neon-astra-dev-team v3.17 deterministic router and gate verifier."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .test_helpers import require_local_git_config, setUpModule
else:
    from test_helpers import require_local_git_config, setUpModule
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import verify_workflow_gate as gate  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_worktree(base: Path, wt_name: str, branch: str) -> tuple[Path, Path, str]:
    require_local_git_config()
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@local")
    _git(repo, "config", "user.name", "Test")
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    base_sha = _git(repo, "rev-parse", "HEAD")
    wt = repo / wt_name
    _git(repo, "worktree", "add", "-b", branch, str(wt), "main")
    return repo, wt, base_sha


class TestVerifyWorkflowGate(unittest.TestCase):
    def test_builtin_self_test_passes(self) -> None:
        report = gate.run_self_test()
        self.assertTrue(report["ok"], msg=report)
        self.assertEqual(report["total"], 25)

    def test_cli_self_test_standalone_and_with_tool_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scripts = root / "core/scripts"
            shutil.copytree(SCRIPTS_DIR, scripts)
            cmd = [sys.executable, "-B", scripts / "verify_workflow_gate.py", "--self-test"]

            def check(expected, *args, ok=True):
                result = subprocess.run([*cmd, *args], capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, ok, result.stderr or result.stdout)
                data = json.loads(result.stdout)
                self.assertEqual(data["tool_library_status"], expected)
                self.assertEqual(data["ok"], ok)
                return data["results"][-1]

            standalone = check("not_present_skipped")
            self.assertGreater(standalone["oversized"], 0)
            tools = root / "tool-library"
            (tools / "scripts").mkdir(parents=True)
            source = tools / "scripts/example.py"
            source.write_text("def example(): pass\n")
            check("present")
            elsewhere = tools.rename(root / "external")
            check("present", "--tool-library-dir", elsewhere)
            (elsewhere / "scripts/example.py").write_text("def example():\n" + "    pass\n" * 100)
            failure = check("present", "--tool-library-dir", elsewhere, ok=False)
            self.assertIn("example grew to 101", failure["failures"][0])
            check("invalid", "--tool-library-dir", tools, ok=False)
            (scripts / "extra.py").write_text("def extra():\n" + "    pass\n" * 100)
            self.assertIn("extra grew to 101", check("not_present_skipped", ok=False)["failures"][0])

    def test_smart_auto_router(self) -> None:
        docs_plan = gate.compute_route(task_kind="docs", module_count=1, risk="low")
        self.assertEqual(docs_plan["developer_reasoning_tier"], "medium")
        self.assertEqual(docs_plan["execution_mode"], "standard")
        self.assertFalse(docs_plan["red_team_required"])

        persist_plan = gate.compute_route(task_kind="feature", module_count=1, risk="medium", has_dod=True)
        self.assertEqual(persist_plan["execution_mode"], "persistent")
        self.assertEqual(persist_plan["developer_reasoning_tier"], "persistent")

        ultra_plan = gate.compute_route(task_kind="feature", module_count=3, risk="high", disjoint=True)
        self.assertEqual(ultra_plan["execution_mode"], "ultra")
        self.assertEqual(ultra_plan["round2_reasoning_tier"], "ultra")
        self.assertTrue(ultra_plan["red_team_required"])

        opt_plan = gate.compute_route(task_kind="optimization", module_count=2, risk="medium")
        self.assertEqual(opt_plan["execution_mode"], "optimization_loop")
        self.assertEqual(opt_plan["max_optimization_rounds"], 3)
        self.assertTrue(opt_plan["red_team_required"])

    def test_repo_root_optimization_attestation_and_canonical_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt, _ = _init_repo_with_worktree(Path(tmp), "wt-opt", "opt/r1")
            shas: list[str] = []
            for idx in (1, 2, 3):
                (wt / f"r{idx}.txt").write_text(f"round {idx}\n", encoding="utf-8")
                _git(wt, "add", ".")
                _git(wt, "commit", "-m", f"round {idx}")
                shas.append(_git(wt, "rev-parse", "HEAD"))
            (wt / "OPTIMIZATION_REPORT.md").write_text("# 7-Point Report\n", encoding="utf-8")

            payload = {
                "stage": "optimization",
                "worktree_isolated": True,
                "worktree_path": "wt-opt",
                "baseline_recorded": True,
                "baseline_test_exit_code": 0,
                "rounds_completed": 3,
                "max_rounds": 3,
                "auto_stopped": True,
                "round_commits": shas,
                "round1_2_developer_model": "gpt-6.3-astra-high",
                "round3_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-dev-opt",
                "round3_session_id": "sess-r3-opt",
                "round3_reasoning_tier": "xhigh",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "ui_changed": False,
                "report_sections_complete": True,
                "report_path": "OPTIMIZATION_REPORT.md",
            }
            self.assertEqual(gate.validate_optimization(payload, repo_root=repo), [])

            # Abbreviated SHA must fail full-commit-SHA check, and duplicate full SHA must fail
            abbr_payload = dict(payload, round_commits=[shas[0], shas[0][:7], shas[2]])
            abbr_failures = gate.validate_optimization(abbr_payload, repo_root=repo)
            self.assertTrue(any("full 40-char" in f for f in abbr_failures), msg=abbr_failures)
            dup_payload = dict(payload, round_commits=[shas[0], shas[0].upper(), shas[2]])
            dup_failures = gate.validate_optimization(dup_payload, repo_root=repo)
            self.assertTrue(any("distinct commits" in f for f in dup_failures), msg=dup_failures)

            # Out-of-order commits must fail
            rev_payload = dict(payload, round_commits=[shas[2], shas[1], shas[0]])
            rev_failures = gate.validate_optimization(rev_payload, repo_root=repo)
            self.assertTrue(any("chronological ancestry" in f for f in rev_failures), msg=rev_failures)

            # P0: non-boolean ui_changed="true" must fail closed
            str_ui = dict(payload, ui_changed="true")
            str_ui_failures = gate.validate_optimization(str_ui, repo_root=repo)
            self.assertTrue(any("ui_changed must be a boolean" in f for f in str_ui_failures), msg=str_ui_failures)

    def test_repo_root_module_fail_closed_scope_attestation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt, base_sha = _init_repo_with_worktree(Path(tmp), "wt-auth", "feat/auth")
            (wt / "src").mkdir(parents=True)
            (wt / "src" / "auth.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "add auth")

            base_payload = {
                "stage": "module",
                "module_name": "auth",
                "worktree_isolated": True,
                "worktree_path": "wt-auth",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["src/auth.py"],
                "modified_files": ["src/auth.py"],
                "test_command": "pytest tests/test_auth.py",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "4 passed",
            }
            self.assertEqual(gate.validate_module(base_payload, repo_root=repo), [])

            # Invalid base_sha must fail closed
            bad_base = dict(base_payload, base_sha="deadbeefdeadbeef")
            bad_base_failures = gate.validate_module(bad_base, repo_root=repo)
            self.assertTrue(any("invalid base_sha" in f for f in bad_base_failures), msg=bad_base_failures)

            # Rename forbidden shared.txt -> src/auth.py must be caught via --no-renames
            _git(wt, "mv", "-f", "shared.txt", "src/auth.py")
            _git(wt, "commit", "-m", "rename forbidden into allowed")
            rename_failures = gate.validate_module(dict(base_payload, base_sha=base_sha), repo_root=repo)
            self.assertTrue(any("shared.txt" in f for f in rename_failures), msg=rename_failures)

            # Multi-commit forbidden change followed by allowed change WITHOUT base_sha must still be caught
            (wt / "src" / "auth.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "followup allowed commit")
            multi_failures = gate.validate_module(base_payload, repo_root=repo)
            self.assertTrue(any("shared.txt" in f for f in multi_failures), msg=multi_failures)

            # Fake .git pointer directory must fail closed
            fake_wt = repo / "wt-fake"
            fake_wt.mkdir()
            (fake_wt / ".git").write_text("gitdir: /nonexistent/path\n", encoding="utf-8")
            fake_failures = gate.validate_module(dict(base_payload, worktree_path="wt-fake"), repo_root=repo)
            self.assertTrue(any("not a live git worktree" in f for f in fake_failures), msg=fake_failures)

            # P1-04: Passing worktree HEAD as base_sha to hide earlier forbidden commit must fail
            wt_head = _git(wt, "rev-parse", "HEAD")
            hide_failures = gate.validate_module(dict(base_payload, base_sha=wt_head), repo_root=repo)
            self.assertTrue(any("not an ancestor of repo_root HEAD" in f for f in hide_failures), msg=hide_failures)

            # P1-04: Trailing-space filename must not match allowed_files via .strip()
            (wt / "src" / "auth.py ").write_text("sneaky\n", encoding="utf-8")
            space_failures = gate.validate_module(dict(base_payload, base_sha=base_sha), repo_root=repo)
            self.assertTrue(any("src/auth.py " in f for f in space_failures), msg=space_failures)
            (wt / "src" / "auth.py ").unlink()

            # P1-05: Copied directory with valid .git pointer is not a registered linked worktree
            import shutil
            copied_wt = repo / "wt-copied"
            shutil.copytree(wt, copied_wt)
            copied_failures = gate.validate_module(dict(base_payload, worktree_path="wt-copied"), repo_root=repo)
            self.assertTrue(any("not a registered linked git worktree" in f for f in copied_failures), msg=copied_failures)

            # P1-05: Ultra peer_worktrees detects relative vs absolute path collision & validates peer
            ultra_collision = dict(
                base_payload,
                execution_mode="ultra",
                peer_worktrees=[{"worktree_path": str(wt.resolve()), "allowed_files": ["src/other.py"]}],
            )
            col_failures = gate.validate_module(ultra_collision, repo_root=repo)
            self.assertTrue(any("collision" in f for f in col_failures), msg=col_failures)

    def test_release_capability_guardrail(self) -> None:
        payload = {
            "stage": "release",
            "developer_model": "gpt-6.3-astra-high",
            "round1_acceptor_model": "gemini-4-neon-high",
            "round1_verdict": "PASS",
            "round2_reviewer_model": "gpt-6.3-astra-xhigh",
                "developer_session_id": "sess-dev-rel",
                "round2_session_id": "sess-r2-rel",
            "round2_reasoning_tier": "xhigh",
            "round2_verdict": "PASS",
            "test_exit_code": 0,
            "skipped_tests": 0,
            "deploy_check_exit_code": 0,
            "unresolved_blockers": 0,
            "release_tag": "v3.5.0",
            "release_notes_path": "RELEASE_NOTES.md",
            "capability_discovery": {"selected_mcp_count": 4, "secrets_on_disk": True},
        }
        failures = gate.validate_release(payload)
        self.assertTrue(any("max_mcp guardrail" in f for f in failures), msg=failures)
        self.assertTrue(any("secrets_on_disk" in f for f in failures), msg=failures)


    def test_v316_newline_worktree_canonical_model_and_required_max_rounds(self) -> None:
        # P0-16: separator variants like @ and : must be canonicalized
        self.assertEqual(gate._canonical_model_id("gpt-6.3-astra @ xhigh"), "gpt-6.3-astra")
        self.assertEqual(gate._canonical_model_id("gpt-6.3-astra:xhigh"), "gpt-6.3-astra")
        self.assertEqual(gate._canonical_model_id("gpt-6.3-astra/high"), "gpt-6.3-astra")
        # Duplicate dev & reviewer using @ / : variants must fail independence check
        bad_rel = {
            "stage": "release",
            "developer_model": "gpt-6.3-astra @ high",
            "round1_acceptor_model": "gemini-4-neon-high",
            "round1_verdict": "PASS",
            "round2_reviewer_model": "gpt-6.3-astra:xhigh",
            "developer_session_id": "same-sess",
            "round2_session_id": "same-sess",
            "round2_reasoning_tier": "xhigh",
            "round2_verdict": "PASS",
            "test_exit_code": 0,
            "skipped_tests": 0,
            "deploy_check_exit_code": 0,
            "unresolved_blockers": 0,
            "release_tag": "v3.17.0",
            "release_notes_path": "RELEASE_NOTES.md",
        }
        rel_f = gate.validate_release(bad_rel)
        self.assertTrue(any("distinct" in f or "session" in f for f in rel_f), msg=rel_f)

        # P1-06: missing max_rounds in optimization payload must fail closed
        opt_missing_mr = {
            "stage": "optimization",
            "worktree_isolated": True,
            "worktree_path": "wt-opt",
            "baseline_recorded": True,
            "baseline_test_exit_code": 0,
            "rounds_completed": 3,
            "auto_stopped": True,
            "round_commits": ["a" * 40, "b" * 40, "c" * 40],
            "round1_2_developer_model": "gpt-6.3-astra-high",
            "round3_reviewer_model": "gpt-6.3-astra-xhigh",
            "developer_session_id": "sess-dev",
            "round3_session_id": "sess-r3",
            "round3_reasoning_tier": "xhigh",
            "tests_deleted": 0,
            "skipped_tests": 0,
            "final_test_exit_code": 0,
            "ui_changed": False,
            "report_sections_complete": True,
            "report_path": "OPTIMIZATION_REPORT.md",
        }
        mr_f = gate.validate_optimization(opt_missing_mr)
        self.assertTrue(any("max_rounds" in f for f in mr_f), msg=mr_f)

        # P0-15: linked worktree directory name with trailing newline must be verified without stripping
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt, _ = _init_repo_with_worktree(Path(tmp), "wt-nl\n", "feat/nl")
            (wt / "a.py").write_text("x = 1\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "nl")
            mod_payload = {
                "stage": "module",
                "module_name": "nl",
                "worktree_isolated": True,
                "worktree_path": "wt-nl\n",
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["a.py"],
                "modified_files": ["a.py"],
                "test_command": "pytest",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "1 passed",
            }
            self.assertEqual(gate.validate_module(mod_payload, repo_root=repo), [])



    def test_v317_ultra_pinned_design_base_sha_and_reviewer_tier(self) -> None:
        # P1-07: Ultra route accepts ultra reviewer tier and emits runner_review_codex_tier
        route = gate.compute_route(task_kind="algorithm", module_count=4, risk="high", disjoint=True)
        self.assertEqual(route["execution_mode"], "ultra")
        self.assertIn("runner_review_codex_tier", route)
        self.assertIn(route["runner_review_codex_tier"], ("xhigh", "max"))
        self.assertIn("ultra", gate.SAME_MODEL_REVIEW_TIERS)
        rel_ultra = {
            "stage": "release",
            "release_tag": "v3.17.0",
            "developer_model": "gpt-6.3-astra-high",
            "developer_session_id": "sess-dev-1",
            "round1_acceptor_model": "gemini-4-neon-high",
            "round1_verdict": "PASS",
            "round2_reviewer_model": "gpt-6.3-astra-ultra",
            "round2_session_id": "sess-rev-2",
            "round2_reasoning_tier": "ultra",
            "round2_verdict": "PASS",
            "test_exit_code": 0,
            "skipped_tests": 0,
            "deploy_check_exit_code": 0,
            "unresolved_blockers": 0,
            "fix_rounds_used": 0,
            "release_notes_path": "RELEASE.md",
        }
        self.assertEqual(gate.validate_release(rel_ultra), [])

        # P1-06: validate_module with pinned DESIGN base_sha excludes DESIGN.md from module diff
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt, _ = _init_repo_with_worktree(Path(tmp), "wt-ultra", "feat/ultra")
            (wt / "DESIGN.md").write_text("# Design\n", encoding="utf-8")
            _git(wt, "add", "DESIGN.md")
            _git(wt, "commit", "-m", "design")
            design_sha = _git(wt, "rev-parse", "HEAD")
            _git(repo, "update-ref", "refs/neon-astra/design/run-u1", design_sha)
            (wt / "mod.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "mod.py")
            _git(wt, "commit", "-m", "module work")
            mod_payload = {
                "stage": "module",
                "module_name": "mod",
                "worktree_isolated": True,
                "worktree_path": "wt-ultra",
                "base_sha": design_sha,
                "developer_model": "gpt-6.3-astra-high",
                "module_acceptor_model": "gemini-4-neon-high",
                "allowed_files": ["mod.py"],
                "modified_files": ["mod.py"],
                "test_command": "pytest",
                "test_exit_code": 0,
                "skipped_tests": 0,
                "evidence_output": "1 passed",
            }
            self.assertEqual(gate.validate_module(mod_payload, repo_root=repo), [])



    def test_v318_optimization_same_model_r3_rejects_ultra(self) -> None:
        # P1-04: Optimization R3 same-model independent-session exception allows only xhigh/max, not ultra
        self.assertNotIn("ultra", gate.SAME_MODEL_OPT_REVIEW_TIERS)
        with tempfile.TemporaryDirectory() as tmp:
            repo, wt, base_sha = _init_repo_with_worktree(Path(tmp), "wt-opt", "opt/r18")
            (wt / "opt.py").write_text("x = 2\n", encoding="utf-8")
            _git(wt, "add", "opt.py")
            _git(wt, "commit", "-m", "opt round 1")
            c1 = _git(wt, "rev-parse", "HEAD")
            (wt / "OPT.md").write_text("# Opt Report\n", encoding="utf-8")
            opt_payload = {
                "stage": "optimization",
                "worktree_isolated": True,
                "base_sha": base_sha,
                "worktree_path": "wt-opt",
                "baseline_recorded": True,
                "baseline_test_exit_code": 0,
                "max_rounds": 3,
                "rounds_completed": 1,
                "auto_stopped": True,
                "report_sections_complete": True,
                "report_path": "OPT.md",
                "round_commits": [c1],
                "round1_2_developer_model": "astra",
                "round3_reviewer_model": "astra",
                "developer_session_id": "sess-1",
                "round3_session_id": "sess-2",
                "round3_reasoning_tier": "ultra",
                "tests_deleted": 0,
                "skipped_tests": 0,
                "final_test_exit_code": 0,
                "ui_changed": False,
                "final_verdict": "PASS",
            }
            errs = gate.validate_optimization(opt_payload, repo_root=repo)
            self.assertTrue(any("round3_reviewer_model" in e for e in errs), msg=errs)
            opt_payload["round3_reasoning_tier"] = "xhigh"
            self.assertEqual(gate.validate_optimization(opt_payload, repo_root=repo), [])


if __name__ == "__main__":
    unittest.main()
