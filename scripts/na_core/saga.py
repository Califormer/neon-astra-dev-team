"""Durable, ordered compensation for compare-and-swap ref transitions."""
from __future__ import annotations

from . import git_cas
from .graph_engine import digest


def journal_intent(ctx, target, old, new, ownership=None):
    stack = ctx.state["policy"].setdefault("saga", [])
    if stack and stack[-1]["status"] in {"intent", "compensating", "irreversible"}:
        raise RuntimeError("unreconciled saga operation")
    record = dict(target_ref=target, old_sha=old, new_sha=new, ownership=ownership, index=len(stack))
    record.update(id=digest([ctx.state["run_id"], record]), status="intent")
    stack.append(record)
    _write(ctx, record, "compensation_registered")
    return record


def _write(ctx, record, event):
    ctx.store.save_run(ctx.state, audit={"stage": "SAGA", "event": event, "detail": dict(record)})


def _position(ctx, record):
    ref = record["target_ref"]
    if git_cas._is_symbolic_ref(ctx.repo, ref):
        raise RuntimeError("saga target is symbolic")
    actual = git_cas._git_ref_sha(ctx.repo, ref)
    if actual == record["old_sha"]:
        return "restored"
    if actual != record["new_sha"]:
        raise RuntimeError("saga target diverged, operator review required")
    if record["ownership"] and not git_cas._has_git_promotion_ownership(ctx.repo, record["ownership"], actual):
        raise RuntimeError("saga ownership lost, operator review required")
    return "applied"


def reconcile(ctx):
    stack = ctx.state["policy"].get("saga", [])
    if not stack:
        return
    record = stack[-1]
    if record["status"] == "irreversible":
        raise RuntimeError("irreversible effect, operator review required")
    if record["status"] == "intent":
        record["status"] = "completed" if _position(ctx, record) == "applied" else "cancelled"
        _write(ctx, record, "compensation_" + record["status"])
    elif record["status"] == "completed" and not ctx.state["policy"].get("pending_rollback"):
        if _position(ctx, record) != "applied":
            raise RuntimeError("completed saga effect changed, operator review required")


def append_compensation_event(ctx, record):
    record["status"] = "compensated"
    _write(ctx, record, "compensation_executed")


def compensate(ctx, **checkout):
    """Leave an in-progress record on any error. A restored ref never receives another CAS."""
    for record in reversed(ctx.state["policy"].get("saga", [])):
        status = record["status"]
        if status in {"compensated", "cancelled"}:
            continue
        if status not in {"intent", "completed", "compensating"}:
            raise RuntimeError("unsafe compensation, operator review required")
        position = _position(ctx, record)
        if status == "intent" and position == "restored":
            record["status"] = "cancelled"
            _write(ctx, record, "compensation_cancelled")
            continue
        if status != "compensating":
            record["status"] = "compensating"
            _write(ctx, record, "compensation_intent")
        if position == "applied":
            git_cas._rollback_target_safe(ctx.repo, record["target_ref"], record["new_sha"],
                                          record["old_sha"], promo_ref=record["ownership"], **checkout)
        if _position(ctx, record) != "restored":
            raise RuntimeError("compensation did not restore target")
        append_compensation_event(ctx, record)


def rollback(ctx, candidate, **checkout):
    policy = ctx.state["policy"]
    if not policy.get("saga"):
        # Legacy ledgers already have a durable ROLLBACK_INTENT.
        git_cas._rollback_target_safe(ctx.repo, ctx.target_ref, candidate, ctx.state["pre_merge_sha"],
                                      promo_ref=ctx.promo_ref, **checkout)
        return
    deadline = getattr(git_cas._GIT_DEADLINE_LOCAL, "deadline", None)
    git_cas._GIT_DEADLINE_LOCAL.deadline = None
    try:
        compensate(ctx, **checkout)
    finally:
        git_cas._GIT_DEADLINE_LOCAL.deadline = deadline


def verify_journal(ctx):
    """Check the persisted stack against the latest authenticated event for every entry."""
    from .util import strict_json_loads

    state = ctx.state
    records = {}
    for row in ctx.store.conn.execute(
            "SELECT detail_json FROM audit_events WHERE run_id=? AND stage='SAGA' ORDER BY id", (state["run_id"],)):
        record = strict_json_loads(row[0])
        records[record["index"]] = record
    if list(records.values()) != state["policy"].get("saga", []):
        raise ValueError("saga stack disagrees with audit events")
