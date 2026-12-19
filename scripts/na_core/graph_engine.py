"""A closed transition vocabulary around the mandatory workflow gates."""
from __future__ import annotations

import hashlib
import json

_TRANSITIONS = {
    ("INIT", "start"): "BUILD", ("BUILD", "built"): "VERIFY",
    ("VERIFY", "retry"): "BUILD", ("VERIFY", "recheck"): "VERIFY",
    ("VERIFY", "passed"): "RELEASE", ("RELEASE", "finished"): "DONE",
}
_FIELDS = {"round": int, "fail_count": int, "mode": str, "event": str, "stage": str}
DEFAULT_GRAPH = {
    "max_transitions": 256,
    "edges": [{"from": src, "event": event, "to": dest} for (src, event), dest in _TRANSITIONS.items()],
}


def digest(value):
    raw = json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _validate_test(test):
    if not isinstance(test, dict) or set(test) != {"op", "field", "value"}:
        raise ValueError("invalid predicate shape")
    op, field, value = test["op"], test["field"], test["value"]
    if op not in ("eq", "gt", "in") or not isinstance(field, str) or field not in _FIELDS:
        raise ValueError("unknown predicate")
    values = value if op == "in" else [value]
    if (not isinstance(values, list) or not values or any(type(v) is not _FIELDS[field] for v in values)
            or (op == "gt" and _FIELDS[field] is not int)):
        raise ValueError("invalid predicate type")


def predicate(test, facts):
    _validate_test(test)
    actual = facts.get(test["field"])
    if type(actual) is not _FIELDS[test["field"]]:
        return False
    op, value = test["op"], test["value"]
    if op == "eq":
        return actual == value
    if op == "gt":
        return actual > value
    return actual in value


def validate_graph(graph):
    if not isinstance(graph, dict) or set(graph) != {"max_transitions", "edges"}:
        raise ValueError("invalid graph shape")
    bound, edges = graph["max_transitions"], graph["edges"]
    if type(bound) is not int or not 1 <= bound <= 100000 or not isinstance(edges, list):
        raise ValueError("invalid graph transition bound or edges")
    seen = set()
    for edge in edges:
        if (not isinstance(edge, dict) or set(edge) - {"from", "event", "to", "when"} or
                not all(isinstance(edge.get(k), str) for k in ("from", "event", "to"))):
            raise ValueError("invalid graph edge")
        key = edge["from"], edge["event"]
        if key in seen or _TRANSITIONS.get(key) != edge["to"]:
            raise ValueError("duplicate or forbidden transition")
        seen.add(key)
        if "when" in edge:
            _validate_test(edge["when"])
            if edge["when"]["field"] == "event" and not predicate(edge["when"], edge):
                raise ValueError("unreachable edge")
    required = {key for key in _TRANSITIONS if key[1] not in {"retry", "recheck"}}
    if not required <= seen:
        raise ValueError("terminal is unreachable through mandatory gates")
    return graph


def configure(ctx, cfg):
    policy = ctx.state["policy"]
    graph = validate_graph(cfg.graph if cfg.graph is not None else DEFAULT_GRAPH)
    fingerprint = digest([cfg.formula_sha256, graph])
    if policy.setdefault("formula_sha256", fingerprint) != fingerprint:
        raise ValueError("formula changed on resume")
    ctx.graph = graph
    ctx.store.transition_limit = graph["max_transitions"]


def check_binding(ctx):
    state, store = ctx.state, ctx.store
    policy = state["policy"]
    binding = {key: policy[key] for key in ("formula_sha256", "protection", "sandbox", "rules_sha256")}
    for key in ("adapter_sha256", "require_structured_verdict", "require_review_isolation", "review_block_severity"):
        if key in policy:
            binding[key] = policy[key]
    saved = store.last_audit_detail(state["run_id"], "GRAPH", "GRAPH_BOUND")
    if saved is not None and saved != binding:
        raise ValueError("graph or protection binding disagrees with audit history")
    return binding if saved is None else None


def advance(ctx, event, *, preview=False, reserve=0):
    state, store = ctx.state, ctx.store
    policy = state["policy"]
    source = policy.get("node", "INIT")
    if event == "resume":
        target = "INIT"
    elif event == "recover":
        target = "RELEASE"
    else:
        metrics = policy.get("progress", {}).get("metrics") or {}
        facts = dict(event=event, mode=state["mode"], round=policy.get("fix_rounds_used", 0),
                     stage=state["current_stage"], fail_count=metrics.get("fail_count"))
        target = next((edge["to"] for edge in ctx.graph["edges"]
                       if edge["from"] == source and edge["event"] == event
                       and ("when" not in edge or predicate(edge["when"], facts))), None)
    if target is None or store.transition_count(state["run_id"]) + reserve >= ctx.graph["max_transitions"]:
        return ctx.trip_breaker("TRIPPED_GRAPH", f"transition denied or bound reached: {source}/{event}")
    if preview:
        return None
    policy["node"] = target
    ctx.sync_elapsed()
    store.save_run(state, audit={"stage": "GRAPH", "event": "GRAPH_EDGE",
                   "detail": {"from": source, "event": event, "to": target, "formula": policy["formula_sha256"]}})
    return None
