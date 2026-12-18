"""Live Git and SQLite acceptance suite for the runner CLI."""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .ledger import RepoLock, StateStore
from .git_cas import _git, _git_common_dir, _git_ref_sha
from .orchestrator import (
    EXIT_CIRCUIT_BREAKER, EXIT_FAILED, EXIT_MERGE_CONFLICT, EXIT_OK, EXIT_ROLLED_BACK,
    EXIT_USAGE, run_workflow,
)


def _init_temp_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, ["init", "-b", "main"])
    _git(repo, ["config", "user.email", "test@example.invalid"])
    _git(repo, ["config", "user.name", "Test Bot"])
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    (repo / "shared.txt").write_text("line1\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, ["add", "."])
    _git(repo, ["commit", "-m", "init"])
    return _git_ref_sha(repo, "HEAD")


def run_self_test() -> dict[str, Any]:
    """24-case live git + SQLite WAL + adversarial regression suite."""
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="na-runner-selftest-") as td:
        base = Path(td)
        dev_cmd = (
            'python3 -c \'import os, pathlib, subprocess, json; '
            'm=os.environ["NA_MODULE"]; '
            'pathlib.Path(f"{m}.txt").write_text(m+"\\n"); '
            'subprocess.run(["git","add","."],check=True); '
            'subprocess.run(["git","commit","-m",f"feat: {m}"],check=True); '
            'print(json.dumps({"usage": {"input_tokens": 800, "output_tokens": 400}}))\''
        )
        ok_rev = "test -f auth.txt && test -f billing.txt && echo 'Verdict: PASS'"
        simple_rev = "echo 'Verdict: PASS'"

        # 1. Parallel worktrees + integrated review sees BOTH files + SQLite WAL
        r1 = base / "repo1"
        _init_temp_git_repo(r1)
        rc, st = run_workflow(r1, modules=["auth", "billing"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=ok_rev, deploy_check_cmd="test -f auth.txt && test -f billing.txt")
        with StateStore(r1 / ".neon-astra" / "state.db") as s1:
            jmode = s1.journal_mode()
            events = s1.list_audit_events(st["run_id"])
        results.append({"case": "e2e_parallel_integrated_review_wal", "passed": rc == EXIT_OK and st["status"] == "DONE" and jmode == "wal" and (r1 / "auth.txt").is_file() and (r1 / "billing.txt").is_file() and st["usage"]["tokens"] == 2400 and len(events) >= 5})

        # 2. Subdirectory invocation refuses to clobber dirty root README.md
        r2 = base / "repo2"
        m2 = _init_temp_git_repo(r2)
        (r2 / "README.md").write_text("dirty root edit\n", encoding="utf-8")
        rc2, _ = run_workflow(r2 / "src", modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "subdir_invocation_preserves_dirty_root", "passed": rc2 == EXIT_FAILED and _git_ref_sha(r2, "refs/heads/main") == m2 and (r2 / "README.md").read_text() == "dirty root edit\n"})

        # 3. Rollback from different topic branch preserves main AND dirty topic edits
        r3 = base / "repo3"
        m3 = _init_temp_git_repo(r3)
        _git(r3, ["checkout", "-b", "topic"])
        (r3 / "README.md").write_text("dirty topic\n", encoding="utf-8")
        rc3, _ = run_workflow(r3, base_branch="main", modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd="exit 1")
        results.append({"case": "rollback_preserves_target_and_topic_edits", "passed": rc3 == EXIT_ROLLED_BACK and _git_ref_sha(r3, "refs/heads/main") == m3 and (r3 / "README.md").read_text() == "dirty topic\n"})

        # 4. Nested Codex JSONL BLOCKED rejected & resume without review_cmd blocked
        r4 = base / "repo4"
        m4 = _init_temp_git_repo(r4)
        nested_block = 'python3 -c \'import json; print(json.dumps({"item": {"type": "agent_message", "text": "BLOCKED — missing proof"}}))\''
        rc4a, st4a = run_workflow(r4, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=nested_block)
        rc4b, _ = run_workflow(r4, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", resume_run_id=st4a["run_id"])
        results.append({"case": "nested_jsonl_blocked_and_resume_requires_review", "passed": rc4a == EXIT_FAILED and rc4b == EXIT_USAGE and _git_ref_sha(r4, "refs/heads/main") == m4})

        # 5. Wall-clock < 50ms fails closed (never skips REVIEW)
        r5 = base / "repo5"
        m5 = _init_temp_git_repo(r5)
        rc5, st5 = run_workflow(r5, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, max_wall_seconds=0.01)
        results.append({"case": "wall_clock_fails_closed_no_review_skip", "passed": rc5 == EXIT_CIRCUIT_BREAKER and st5["status"] == "TRIPPED_TIMEOUT" and _git_ref_sha(r5, "refs/heads/main") == m5})

        # 6. Multi-module conflict leaves base_branch untouched
        r6 = base / "repo6"
        m6 = _init_temp_git_repo(r6)
        conflict_dev = 'python3 -c \'import os, pathlib, subprocess; m=os.environ["NA_MODULE"]; pathlib.Path("shared.txt").write_text(f"c-{m}\\n"); subprocess.run(["git","add","shared.txt"],check=True); subprocess.run(["git","commit","-m",f"e {m}"],check=True)\''
        rc6, st6 = run_workflow(r6, modules=["a", "b"], dev_cmd=conflict_dev, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "atomic_integration_conflict_untouched_base", "passed": rc6 == EXIT_MERGE_CONFLICT and _git_ref_sha(r6, "refs/heads/main") == m6 and st6.get("merge_conflicts", {}).get("files") == ["shared.txt"]})

        # 7. Uncommitted dev work rejected & worktree preserved (even with showUntrackedFiles=no)
        r7 = base / "repo7"
        _init_temp_git_repo(r7)
        _git(r7, ["config", "status.showUntrackedFiles", "no"])
        rc7, st7 = run_workflow(r7, modules=["m1"], dev_cmd="echo wip > wip.txt", test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "uncommitted_work_rejected_under_untracked_no", "passed": rc7 == EXIT_FAILED and Path(st7["worktrees"][0]["path"]).joinpath("wip.txt").is_file()})

        # 8. Review mutating candidate worktree rejected
        r8 = base / "repo8"
        m8 = _init_temp_git_repo(r8)
        rc8, _ = run_workflow(r8, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="echo hacked >> README.md && echo PASS")
        results.append({"case": "review_mutating_candidate_rejected", "passed": rc8 == EXIT_FAILED and _git_ref_sha(r8, "refs/heads/main") == m8})

        # 9. Detached HEAD build commit still integrated via immutable commit_sha
        r9 = base / "repo9"
        _init_temp_git_repo(r9)
        detach_dev = 'python3 -c \'import pathlib, subprocess; subprocess.run(["git","checkout","--detach"],check=True); pathlib.Path("det.txt").write_text("ok\\n"); subprocess.run(["git","add","det.txt"],check=True); subprocess.run(["git","commit","-m","det"],check=True)\''
        rc9, _ = run_workflow(r9, modules=["m1"], dev_cmd=detach_dev, test_cmd="git diff --exit-code", review_cmd="test -f det.txt && echo PASS")
        results.append({"case": "detached_head_build_integrated_by_sha", "passed": rc9 == EXIT_OK and (r9 / "det.txt").is_file()})

        # 10. Module slug collision rejected upfront
        r10 = base / "repo10"
        _init_temp_git_repo(r10)
        rc10, _ = run_workflow(r10, modules=["api/ui", "api-ui"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "module_slug_collision_rejected", "passed": rc10 == EXIT_USAGE})

        # 11. Invalid UTF-8 in failing deploy_check still rolls back cleanly
        r11 = base / "repo11"
        m11 = _init_temp_git_repo(r11)
        rc11, _ = run_workflow(r11, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd="python3 -c 'import sys; sys.stdout.buffer.write(b\"\\xff\\xfe\"); sys.exit(1)'")
        results.append({"case": "invalid_utf8_deploy_rolls_back", "passed": rc11 == EXIT_ROLLED_BACK and _git_ref_sha(r11, "refs/heads/main") == m11})

        # 12. Process-group timeout kills descendants & bounds pipe wait
        r12 = base / "repo12"
        _init_temp_git_repo(r12)
        t0 = time.monotonic()
        rc12, st12 = run_workflow(r12, modules=["m1"], design_cmd="sh -c 'sleep 5 & wait'", dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, step_timeout_seconds=0.2)
        results.append({"case": "process_group_timeout_bounded", "passed": rc12 == EXIT_CIRCUIT_BREAKER and st12["status"] == "TRIPPED_TIMEOUT" and (time.monotonic() - t0) < 2.0})

        # 13. Deploy budget breaker preserves worktrees for authorized resume
        r13 = base / "repo13"
        _init_temp_git_repo(r13)
        rc13a, st13a = run_workflow(r13, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd='python3 -c \'import json; print(json.dumps({"tokens": 5000}))\'', max_tokens=3000)
        rc13b, st13b = run_workflow(r13, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd='echo ok', max_tokens=10000, resume_run_id=st13a["run_id"])
        results.append({"case": "deploy_budget_breaker_resumable", "passed": rc13a == EXIT_CIRCUIT_BREAKER and rc13b == EXIT_OK and st13b["status"] == "DONE"})

        # 14. Common-dir lock blocks concurrent run from linked worktree
        r14 = base / "repo14"
        _init_temp_git_repo(r14)
        common = _git_common_dir(r14)
        with RepoLock(common / "neon-astra-runner.lock"):
            rc14, st14 = run_workflow(r14, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "common_dir_lock_blocks_concurrent", "passed": rc14 == EXIT_FAILED and st14["status"] == "LOCKED"})

        # 15. Ignored local file is never overwritten on promotion (--no-overwrite-ignore)
        r15 = base / "repo15"
        m15 = _init_temp_git_repo(r15)
        (r15 / ".gitignore").write_text("local.conf\n", encoding="utf-8")
        _git(r15, ["add", ".gitignore"])
        _git(r15, ["commit", "-m", "ignore local.conf"])
        m15 = _git_ref_sha(r15, "HEAD")
        (r15 / "local.conf").write_text("secret=keep\n", encoding="utf-8")
        ign_dev = [sys.executable, "-c", 'import pathlib, subprocess; pathlib.Path("local.conf").write_text("hacked\\n"); subprocess.run(["git","add","-f","local.conf"],check=True); subprocess.run(["git","commit","-m","force ign"],check=True)']
        rc15, _ = run_workflow(r15, modules=["m1"], dev_cmd=ign_dev, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "ignored_local_file_not_overwritten", "passed": rc15 == EXIT_FAILED and _git_ref_sha(r15, "refs/heads/main") == m15 and (r15 / "local.conf").read_text() == "secret=keep\n"})

        # 16. Candidate modifying .neon-astra/state.db rejected before review/promote
        r16 = base / "repo16"
        m16 = _init_temp_git_repo(r16)
        db_dev = [sys.executable, "-c", 'import pathlib, subprocess; p=pathlib.Path(".neon-astra"); p.mkdir(exist_ok=True); (p/"state.db").write_text("corrupt"); subprocess.run(["git","add","-f",".neon-astra/state.db"],check=True); subprocess.run(["git","commit","-m","poison db"],check=True)']
        rc16, st16 = run_workflow(r16, modules=["m1"], dev_cmd=db_dev, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "candidate_ledger_pollution_rejected", "passed": rc16 == EXIT_FAILED and _git_ref_sha(r16, "refs/heads/main") == m16 and "reserved" in (st16.get("error") or "")})

        # 17. Dirty _integrate worktree preserved (never force-deleted) on resume
        r17 = base / "repo17"
        _init_temp_git_repo(r17)
        rc17a, st17a = run_workflow(r17, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="echo BLOCKED")
        integ17 = Path(st17a["integration_worktree"]["path"])
        (integ17 / "unsaved_note.txt").write_text("keep me\n", encoding="utf-8")
        rc17b, _ = run_workflow(r17, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, resume_run_id=st17a["run_id"])
        results.append({"case": "dirty_integrate_worktree_preserved_on_resume", "passed": rc17a == EXIT_FAILED and rc17b == EXIT_FAILED and (integ17 / "unsaved_note.txt").read_text() == "keep me\n"})

        # 18. Mixed PASS + [Blocked] and markdown Verdict: **BLOCKED** rejected
        r18 = base / "repo18"
        m18 = _init_temp_git_repo(r18)
        rc18a, _ = run_workflow(r18, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="printf 'PASS smoke\n[Blocked] defect\n'")
        rc18b, _ = run_workflow(r18, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="echo 'Verdict: **BLOCKED**'")
        results.append({"case": "mixed_and_markdown_blocked_rejected", "passed": rc18a == EXIT_FAILED and rc18b == EXIT_FAILED and _git_ref_sha(r18, "refs/heads/main") == m18})

        # 19. branch.main.mergeOptions=--squash does not bypass promotion (--no-squash)
        r19 = base / "repo19"
        _init_temp_git_repo(r19)
        _git(r19, ["config", "branch.main.mergeOptions", "--squash"])
        rc19, st19 = run_workflow(r19, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev)
        results.append({"case": "merge_options_squash_overridden", "passed": rc19 == EXIT_OK and _git_ref_sha(r19, "refs/heads/main") == st19["final_sha"]})

        # 20. Configured design_cmd / deploy_check_cmd cannot be dropped on resume
        r20 = base / "repo20"
        _init_temp_git_repo(r20)
        rc20a, st20a = run_workflow(r20, modules=["m1"], design_cmd="exit 1", dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd="echo ok")
        rc20b, _ = run_workflow(r20, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, resume_run_id=st20a["run_id"])
        results.append({"case": "required_gates_persisted_on_resume", "passed": rc20a == EXIT_FAILED and rc20b == EXIT_USAGE})

        # 21. Deploy check mutating _integrate triggers rollback
        r21 = base / "repo21"
        m21 = _init_temp_git_repo(r21)
        rc21, st21 = run_workflow(r21, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, deploy_check_cmd="echo tamper >> README.md")
        results.append({"case": "deploy_check_mutation_rolls_back", "passed": rc21 == EXIT_ROLLED_BACK and st21["status"] == "ROLLED_BACK" and _git_ref_sha(r21, "refs/heads/main") == m21})

        # 22. Resume rejects wrong repo with shared --db
        r22a, r22b = base / "repo22a", base / "repo22b"
        _init_temp_git_repo(r22a)
        _init_temp_git_repo(r22b)
        db22 = base / "shared22.db"
        rc22a, st22a = run_workflow(r22a, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="echo BLOCKED", db_path=db22)
        rc22b, _ = run_workflow(r22b, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, resume_run_id=st22a["run_id"], db_path=db22)
        results.append({"case": "resume_rejects_wrong_repo", "passed": rc22a == EXIT_FAILED and rc22b == EXIT_USAGE})

        # 23. Invalidated BUILD resets stale commit so dev_cmd=true fails instead of reshipping
        r23 = base / "repo23"
        m23 = _init_temp_git_repo(r23)
        rc23a, st23a = run_workflow(r23, modules=["m1"], dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd="echo BLOCKED")
        rc23b, _ = run_workflow(r23, modules=["m1"], dev_cmd="true", test_cmd="git diff --exit-code", review_cmd=simple_rev, resume_run_id=st23a["run_id"])
        results.append({"case": "invalidated_build_does_not_reuse_stale_commit", "passed": rc23a == EXIT_FAILED and rc23b == EXIT_FAILED and _git_ref_sha(r23, "refs/heads/main") == m23})

        r24 = base / "repo24"
        _init_temp_git_repo(r24)
        setsid_cmd = [sys.executable, "-I", "-S", "-c", (
            "import os, time\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    print('{\"tokens\": 400}', flush=True)\n"
            "time.sleep(10)\n"
        )]
        # Allow the subreaper and detached interpreter to start on busy hosts.
        t24 = time.monotonic()
        rc24, st24 = run_workflow(r24, modules=["m1"], design_cmd=setsid_cmd, dev_cmd=dev_cmd, test_cmd="git diff --exit-code", review_cmd=simple_rev, step_timeout_seconds=0.75)
        results.append({"case": "setsid_timeout_preserves_usage_and_bounds_time", "passed": rc24 == EXIT_CIRCUIT_BREAKER and st24["usage"]["tokens"] == 400 and (time.monotonic() - t24) < 2.5})

    return {"ok": all(r["passed"] for r in results), "total": len(results), "results": results}
