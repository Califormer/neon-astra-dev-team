#!/usr/bin/env python3
"""Measure local lifecycle operations in a disposable Git repository."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from na_core import git_cas as git
from na_core.ledger import StateStore
from na_core.orchestrator import _new_run, _RunInputs
from na_core.self_test import _init_temp_git_repo


@contextmanager
def measure(times, name):
    start = perf_counter()
    yield
    times[name] = (perf_counter() - start) * 1000


def sample(root):
    repo, tree, db = root / "repo", root / "tree", root / "state.db"
    base = _init_temp_git_repo(repo)
    times = {}
    with measure(times, "worktree_create"):
        git._create_worktree(repo, tree, None, base)
    (tree / "shared.txt").write_text("line2\n")
    git._git(tree, ["commit", "-qam", "candidate"])
    candidate = git._git_ref_sha(tree, "HEAD")
    with measure(times, "worktree_remove"):
        ok, error = git._safe_remove_worktree(repo, tree, expected_branch_shas={candidate})
        if not ok:
            raise RuntimeError(error)

    inputs = _RunInputs(mode="standard", modules=None, base_branch="main", allow_noop_stages=True,
                        design_cmd=None, dev_cmd=None, review_cmd=None, deploy_check_cmd=None,
                        codex_dev_prompt=None, codex_review_prompt=None, limits={})
    state = _new_run(repo, git._git_common_dir(repo), db, inputs, "benchmark", {})
    with StateStore(db, hmac_key=secrets.token_bytes(32), audit_anchor_file=root / "anchor") as store:
        store.save_run(state, audit={"stage": "INIT", "event": "START"})
        with measure(times, "audit_append"):
            store.save_run(state, audit={"stage": "TEST", "event": "CHECK", "head": candidate})
        with measure(times, "audit_verify"):
            if not store.verify_audit_chain(state["run_id"]):
                raise RuntimeError("audit verification failed")

    ref = "refs/heads/main"
    with measure(times, "cas_promotion"):
        git._promote_target_safe(repo, ref, base, candidate)
    if git._git_ref_sha(repo, ref) != candidate:
        raise RuntimeError("promotion failed")
    with measure(times, "rollback"):
        git._rollback_target_safe(repo, ref, candidate, base)
    if git._git_ref_sha(repo, ref) != base or not git._git_is_clean(repo):
        raise RuntimeError("rollback failed")
    return times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    samples = []
    for _ in range(1 if args.smoke else 5):
        with TemporaryDirectory() as tmp:
            samples.append(sample(Path(tmp).resolve()))
    timings = {name: round(median(s[name] for s in samples), 3) for name in samples[0]}
    if args.json:
        print(json.dumps({"samples": len(samples), "median_ms": timings}))
    else:
        for name, value in timings.items():
            print(f"{name:20} {value:9.3f} ms")


if __name__ == "__main__":
    main()
