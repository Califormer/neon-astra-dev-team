"""Operator friction backed by an audited, single-use candidate binding."""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import secrets
import sys
import time

from .git_cas import (_git_branch, _git_full_bytes, _git_ref_sha, _is_symbolic_ref,
                      _verify_managed_worktree_identity, _wt_path)
from .graph_engine import digest
from .stages.common import EXIT_CIRCUIT_BREAKER
from .util import cmd_fingerprint

TTL_SECONDS = 3600


def _patterns(value):
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError("expected nonempty protection patterns")
    return sorted(set(v.strip() for v in value))


def configure(ctx, cfg):
    policy = ctx.state["policy"]
    saved = policy.get("protection", {})
    protection = {}
    for key in ("protected_branches", "protected_paths", "max_diff_files", "max_diff_bytes"):
        value = getattr(cfg, key)
        if value is None and key in saved:
            value = saved[key]
        elif key.startswith("protected"):
            value = _patterns(value)
        elif value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid diff threshold")
        protection[key] = value
    if saved and saved != protection:
        raise ValueError("protection policy changed on resume")
    policy["protection"] = protection
    if cfg.approve_checkpoint is not None and (not cfg.resume_run_id or cfg.resume_run_id == "latest"):
        raise ValueError("approval requires an explicit --resume run ID")


def _snapshot(ctx):
    state, repo = ctx.state, ctx.repo
    target, candidate = ctx.target_ref, state["candidate_sha"]
    old = _git_ref_sha(repo, target)
    wt = state["integration_worktree"]
    if (_is_symbolic_ref(repo, target) or old != state["pre_merge_sha"]
            or _verify_managed_worktree_identity(repo, wt) or _git_ref_sha(_wt_path(wt), "HEAD") != candidate):
        raise ValueError("approval target or candidate HEAD changed")
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", old, candidate]
    diff = _git_full_bytes(repo, args + ["--binary"])
    paths = [os.fsdecode(p) for p in _git_full_bytes(repo, args + ["--name-only", "-z"]).split(b"\0") if p]
    policy = state["policy"]
    bound = {k: policy.get(k) for k in ("protection", "required_gates", "formula_sha256", "rules_sha256",
             "sandbox", "enforce_claims", "require_verified_provenance", "require_distinct_reviewer")}
    for key in ("require_structured_verdict", "require_review_isolation", "review_block_severity"):
        if key in policy:
            bound[key] = policy[key]
    bound.update(deploy=cmd_fingerprint(ctx.deploy_check_cmd), limits=state["limits"])
    snapshot = dict(run_id=state["run_id"], repo=str(repo), head=_git_ref_sha(repo, "HEAD"),
                    branch=_git_branch(repo), target_ref=target, target_sha=old, candidate_sha=candidate,
                    diff_sha256=hashlib.sha256(diff).hexdigest(), diff_bytes=len(diff), file_count=len(paths),
                    policy=bound)
    return snapshot, paths


def _triggers(snapshot, paths):
    protection = snapshot["policy"]["protection"]
    ref = snapshot["target_ref"]
    reasons = []
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in protection["protected_branches"]
           for name in (ref, ref.removeprefix("refs/heads/"))):
        reasons.append("protected_branch")
    if any(fnmatch.fnmatchcase(name, pattern) or name.startswith(pattern.rstrip("/") + "/")
           for pattern in protection["protected_paths"] for name in paths):
        reasons.append("protected_path")
    for key, metric in (("max_diff_bytes", "diff_bytes"), ("max_diff_files", "file_count")):
        if protection[key] is not None and snapshot[metric] > protection[key]:
            reasons.append(key)
    return reasons


def brief(checkpoint):
    return json.dumps(checkpoint, sort_keys=True, ensure_ascii=True, indent=2)


def interrupt(ctx, advisory=None):
    state = ctx.state
    policy = state["policy"]
    if ctx.approved:
        recheck(ctx)
        return None
    if not advisory and not any(v != [] and v is not None for v in policy["protection"].values()):
        return None
    snapshot, paths = _snapshot(ctx)
    reasons = _triggers(snapshot, paths)
    if advisory:
        reasons.append(advisory)
    if not reasons:
        return None
    snapshot.update(checkpoint_id=secrets.token_hex(16), expires_at=int(time.time()) + TTL_SECONDS,
                    reasons=reasons, stage=state["current_stage"], paths=paths[:20])
    snapshot["checkpoint_hash"] = digest(snapshot)
    policy["pending_approval"] = snapshot
    state.update(status="AWAITING_APPROVAL", error="operator approval required", approval_brief=brief(snapshot))
    ctx.sync_elapsed()
    ctx.store.save_run(state, audit={"stage": "APPROVAL", "event": "CHECKPOINT_REQUIRED", "detail": snapshot})
    return EXIT_CIRCUIT_BREAKER, state


def _valid(ctx, checkpoint):
    fields = dict(checkpoint)
    expected = fields.pop("checkpoint_hash", None)
    if expected != digest(fields) or time.time() >= fields["expires_at"]:
        return False
    try:
        snapshot, _ = _snapshot(ctx)
    except (RuntimeError, ValueError, OSError):
        return False
    return all(fields[k] == value for k, value in snapshot.items())


def recheck(ctx):
    if ctx.approved and not _valid(ctx, ctx.approved):
        raise RuntimeError("approval invalidated before promotion")


def resume(ctx, requested):
    state, store = ctx.state, ctx.store
    pending = state["policy"].get("pending_approval")
    latest = store.conn.execute(
        "SELECT event FROM audit_events WHERE run_id=? AND stage='APPROVAL' ORDER BY id DESC LIMIT 1",
        (state["run_id"],)).fetchone()
    if bool(pending) != bool(latest and latest[0] == "CHECKPOINT_REQUIRED"):
        raise ValueError("checkpoint state disagrees with audit chain")
    if not pending:
        if latest:
            state["policy"]["approval_invalidated"] = True
        if requested is not None:
            raise ValueError("no pending approval or checkpoint already consumed")
        return None
    if pending != store.last_audit_detail(state["run_id"], "APPROVAL", "CHECKPOINT_REQUIRED"):
        raise ValueError("checkpoint disagrees with audit history")
    if not _valid(ctx, pending):
        return _invalidate(ctx, pending)
    if not requested or requested != pending["checkpoint_id"] or not sys.stdin.isatty():
        state.update(status="AWAITING_APPROVAL", error="matching checkpoint and interactive TTY required",
                     approval_brief=brief(pending))
        return EXIT_CIRCUIT_BREAKER, state
    print(brief(pending), "\nType the checkpoint ID to approve:", file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != requested:
        raise ValueError("confirmation failed")
    if not _valid(ctx, pending):
        return _invalidate(ctx, pending)

    def consume():
        row = store.conn.execute("SELECT status,policy_json FROM runs WHERE run_id=?", (state["run_id"],)).fetchone()
        if (row["status"] != "AWAITING_APPROVAL" or json.loads(row["policy_json"]).get("pending_approval") != pending
                or time.time() >= pending["expires_at"]):
            raise ValueError("stale or consumed checkpoint")
        state["policy"].pop("pending_approval")
        state["policy"]["approval_invalidated"] = True

    store.save_run(state, audit={"stage": "APPROVAL", "event": "CHECKPOINT_CONSUMED", "detail": pending},
                   mutate_state=consume)
    ctx.approved = pending
    return None


def _invalidate(ctx, pending):
    state, store = ctx.state, ctx.store
    state["policy"].pop("pending_approval")
    state["policy"]["approval_invalidated"] = True
    state.update(status="FAILED", error="checkpoint expired or candidate, HEAD, target or policy changed")
    store.save_run(state, audit={"stage": "APPROVAL", "event": "CHECKPOINT_INVALIDATED", "detail": pending})
    return EXIT_CIRCUIT_BREAKER, state
