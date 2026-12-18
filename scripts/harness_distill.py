#!/usr/bin/env python3
"""Replay historical control decisions and report bounded rule proposals."""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

if __package__:
    from .na_core.ledger import StateStore
    from .na_core.util import strict_json_loads
else:
    from na_core.ledger import StateStore
    from na_core.util import strict_json_loads


def distill(rows, policy: dict, max_rules: int, min_hits: int) -> dict:
    existing = policy.get("rules", [])
    if not isinstance(existing, list):
        raise ValueError("policy.rules must be a list")
    used = len(existing)
    known = {(rule["gate"], rule["pattern"]) for rule in existing}
    support = Counter()
    history = defaultdict(set)
    total = 0
    for row in rows:
        total += 1
        payload = strict_json_loads(row["payload_json"])
        pattern = payload.get("normalized_pattern", payload.get("pattern"))
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("decision lacks a normalized pattern")
        gate, action = row["gate"], row["action"]
        history[gate, pattern].add(action)
        if row["layer"] == "L2" and payload.get("raw_summary") != "jev_unavailable":
            support[gate, pattern, action] += 1 + row["hit_count"]

    promoted, rejected = [], []
    for (gate, pattern, action), hits in sorted(support.items(), key=lambda entry: (-entry[1], entry[0])):
        rule = {"gate": gate, "pattern": pattern, "action": action, "hits": hits}
        # An exact-match rule fires only on this partition of the full replay.
        conflicts = history[gate, pattern] - {action}
        if conflicts & {"allow", "safe"}:
            reason = "false_positive"
        elif conflicts:
            reason = "conflicting_outcomes"
        elif hits < min_hits:
            reason = "insufficient_hits"
        elif (gate, pattern) in known:
            reason = "already_present"
        elif used >= max_rules:
            reason = "budget_exceeded"
        else:
            promoted.append(rule)
            used += 1
            continue
        rejected.append({**rule, "reason": reason})
    return {
        "promoted_rules": promoted, "rejected_rules": rejected, "budget_used": used,
        "replay_summary": {"rows": total, "candidates": len(support), "max_rules": max_rules,
                           "false_positives": sum(r["reason"] == "false_positive" for r in rejected)},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--policy", type=Path, help="Existing policy JSON with a rules array (read only)")
    parser.add_argument("--max-rules", type=int, default=30)
    parser.add_argument("--min-hits", type=int, default=3)
    args = parser.parse_args()
    if args.max_rules < 0 or args.min_hits < 1:
        parser.error("max-rules must be nonnegative and min-hits must be positive")
    try:
        policy = strict_json_loads(args.policy.read_text(encoding="utf-8")) if args.policy else {}
        if not isinstance(policy, dict):
            raise ValueError("policy must be a JSON object")
        with StateStore(args.db, read_only=True) as store:
            rows = store.conn.execute("SELECT gate, layer, action, payload_json, hit_count FROM control_decisions")
            report = distill(rows, policy, args.max_rules, args.min_hits)
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
