"""Regenerate allowlisted live evidence. Run with python3 tests/validate_phase4.py."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from test_helpers import PASS_REVIEW, hermetic_git_env

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs/validation"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from na_core.ledger import StateStore
from na_core.version import VERSION

PROJECTS = {
    "python": ("add.py", "def add(a, b): return a + b",
               {"test_add.py": "import unittest, add\nclass Check(unittest.TestCase):\n"
                               "    def test_add(self): self.assertEqual(add.add(2,3),5)"},
               "python3 -B -m unittest", "python3 -B -c 'import add'"),
    "typescript": ("add.js", "module.exports = (a,b) => a+b",
                   {"add.test.js": "require('node:test')('sum', () => "
                                   "require('node:assert/strict').equal(require('./add')(2,3),5))"},
                   "node --test", "node --check add.js"),
    "compiled": ("add.go", "package add\nfunc Add(a,b int) int { return a+b }",
                 {"go.mod": "module add\ngo 1.22", "add_test.go": 'package add\nimport "testing"\n'
                  'func TestAdd(t *testing.T) { if Add(2,3)!=5 { t.Fatal("sum") } }'},
                 "go build ./... && go test ./...", "go test -count=1 ./..."),
}

# Exit in the runner process after durable compensation intent, before Git CAS.
INJECT = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import workflow_runner
from na_core import doctor, sandbox, git_cas
fault = sys.argv.pop(1)
if 'pin' in fault:
    doctor.probe_sandbox = lambda *args: dict(status='PASS', detail='fixture')
    sandbox.configure_backend = lambda *args: sandbox.LocalWorktreeBackend()
if 'crash' in fault:
    git_cas._rollback_target_safe = lambda *args, **kwargs: os._exit(86)
sys.exit(workflow_runner.main())
"""


def exercise(repo, project, case):
    env = hermetic_git_env(os.environ)
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, env=env, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Validation")
    git("config", "user.email", "validation@localhost")
    source, code, files, test, deploy = PROJECTS[project]
    for name, content in files.items():
        (repo / name).write_text(content + "\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    before = git("rev-parse", "main")
    assert not git("status", "--porcelain")
    build = f"echo '{code}' > {source} && git add {source} && git commit -qm implement"
    review = f'test -s "$NA_VERIFICATION_EVIDENCE_PATH" && git diff --check {before} HEAD && ' + PASS_REVIEW
    if case in ("builder", "changed", "missing"):
        build = "exit 17"
    if case == "blocked":
        review = "echo BLOCKED"
    if case != "success":
        deploy = "exit 23"
    db = repo.parent / (repo.name + ".db")
    args = ["--repo", str(repo), "--db", str(db), "--builder-adapter", "shell",
            "--reviewer-adapter", "shell", "--dev-cmd", build, "--test-cmd", test,
            "--review-cmd", review, "--deploy-check-cmd", deploy]

    def run(options, fault=""):
        entry = ["-c", INJECT, str(SCRIPTS), fault] if fault else [str(SCRIPTS / "workflow_runner.py")]
        proc = subprocess.run([sys.executable, "-B", *entry, *options], cwd=repo, env=env,
                              capture_output=True, text=True, timeout=180)
        if "crash" in fault:
            assert proc.returncode == 86, proc.returncode
            return
        result = json.loads(proc.stdout)
        print(project, case, proc.returncode, result["status"], flush=True)
        assert (proc.returncode == 0) == (case == "success")
        return result

    crash = case in ("interrupted", "concurrent")
    pin = case in ("missing", "interrupted")
    run(args + (["--sandbox-backend", "bubblewrap"] if pin else []),
        ("pin" if pin else "") + ("crash" if crash else ""))
    if case in ("changed", "missing"):
        if case == "changed":
            args[args.index("--builder-adapter") + 1] = "gemini"
            args.remove("--dev-cmd")
            args.remove(build)
        result = run(args + ["--resume", "latest"])
        expected = "adapter configuration changed" if case == "changed" else "sandbox unavailable"
        assert expected in result["error"]
    if crash:
        with StateStore(db) as store:
            state = store.load_run()
            assert state["policy"]["pending_rollback"]["from_sha"] == git("rev-parse", "main")
            assert state["policy"]["saga"][-1]["status"] == "compensating"
        if case == "concurrent":
            git("commit", "--allow-empty", "-qm", "independent change")
            competing = git("rev-parse", "main")
        run(["--repo", str(repo), "--db", str(db), "--resume", "latest"])
    final = git("rev-parse", "main")
    with StateStore(db) as store:
        state = store.load_run()
        assert store.verify_audit_chain(state["run_id"])
        rows = store.list_audit_events(state["run_id"])
    events = [r["event"] for r in rows]
    candidate = state.get("candidate_sha")
    if case == "success":
        assert before != final == candidate and {"PROMOTED", "DEPLOY_CHECK_PASS"} <= set(events)
        assert git("show", "main:" + source) == code
    elif case == "concurrent":
        assert final == competing != candidate and state["status"] == "ROLLBACK_FAILED"
    else:
        assert final == before
        if case in ("interrupted", "deploy"):
            assert state["status"] == "ROLLED_BACK" and events.count("compensation_executed") == 1
        else:
            assert ("REVIEW_REJECTED" if case == "blocked" else "STEP_FAILED") in events
    assert all(re.fullmatch("[a-f0-9]{40}", s) for s in (before, final, candidate) if s)
    assert state["status"] in {"DONE", "ROLLED_BACK", "ROLLBACK_FAILED", "FAILED"}
    summary = (f"Workflow {VERSION} · {state['status']} · audit chain verified\n\n"
               f"- Pre-promotion `{before}`\n- Candidate `{candidate or 'absent'}`\n- Final `{final}`\n")
    if case == "success":
        folder = OUT / ("repo-" + project)
        folder.mkdir(exist_ok=True, parents=True)
        assert state["policy"]["sandbox"][0] == "local"
        assert all(p["trust"] == "none" for p in state["policy"]["stage_provenance"].values())
        (folder / "summary.md").write_text(f"# {project} · LIVE\n\n" + summary +
            f"\nLocal shell builder and deterministic shell reviewer, no identity claims. "
            f"Verification ran `{test}`. Deployment check ran `{deploy}`. CAS promoted the candidate.\n")
        with (folder / "events.jsonl").open("w") as out:
            for row in rows:
                if row["duration_ms"] is not None or row["event"] in ("PROMOTED", "PROMOTE_INTENT"):
                    assert row["stage"] in {"BUILD:default", "TEST", "REVIEW", "RELEASE"}
                    assert row["event"] in {"STEP_END", "PROMOTE_INTENT", "PROMOTED", "DEPLOY_CHECK_PASS"}
                    assert row["duration_ms"] is None or type(row["duration_ms"]) is int
                    out.write(json.dumps({k: row[k] for k in ("stage", "event", "duration_ms")}) + "\n")
    return summary


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("validation requires enabled assertions")
    with tempfile.TemporaryDirectory() as tmp:
        def check(project, case):
            repo = Path(tmp) / (project + case)
            repo.mkdir()
            return exercise(repo, project, case)

        for project in PROJECTS:
            check(project, "success")
        folder = OUT / "rollback"
        folder.mkdir(exist_ok=True)
        for case, filename, outcome in (
            ("deploy", "deploy-failure", "Deployment failed. One compensation restored the owned target."),
            ("interrupted", "interrupted-recovery", "Injected process exit before rollback CAS. Resume restored the target once despite a simulated unavailable sandbox pin."),
            ("concurrent", "concurrent-ref-change", "An independent commit advanced main during interruption. Resume preserved it and stopped for operator intervention."),
        ):
            (folder / (filename + ".md")).write_text("# " + outcome + "\n\n" + check("python", case))
        with (folder / "admission.md").open("w") as out:
            for case, title in (("builder", "Builder exit 17"), ("blocked", "Reviewer returned BLOCKED"),
                                ("changed", "Resume refused changed builder adapter"),
                                ("missing", "Resume refused unavailable fixture sandbox pin")):
                if out.tell():
                    out.write("\n")
                out.write(f"## {title}\n\n" + check("python", case))
