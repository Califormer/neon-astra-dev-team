"""Comparable test summaries, with a binary fallback for opaque commands."""
from __future__ import annotations

import re

from .util import cmd_fingerprint

_UNIT = re.compile(r"^Ran (\d{1,9}) tests? in [0-9.]+s\s*\n(OK|FAILED)(?: \(([^)]+)\))?\s*$", re.M)
_PYTEST = re.compile(r"^=* *((?:\d{1,9} [a-z]+(?:, )?)+) in \d+(?:\.\d+)?s(?: \([\d:]+\))? *=* *$", re.M)


def _counts(fields, unittest):
    result = {}
    if not fields:
        return result
    for entry in fields.split(", "):
        match = re.fullmatch(r"(failures|errors|skipped|expected failures|unexpected successes)=(\d{1,9})"
                             if unittest else r"(\d{1,9}) (failed|passed|skipped|errors?|xfailed|xpassed|warnings?)", entry)
        if not match:
            return None
        key, value = match.groups() if unittest else match.groups()[::-1]
        key = {"error": "errors", "warning": "warnings"}.get(key, key)
        if key in result:
            return None
        result[key] = int(value)
    return result


def parse_result(text, exit_code):
    unit, pytest = list(_UNIT.finditer(text)), list(_PYTEST.finditer(text))
    if len(unit) + len(pytest) != 1 or exit_code not in (0, 1):
        return None
    if unit:
        total, status, fields = unit[0].groups()
        total = int(total)
        if (status == "OK") != (exit_code == 0) or len(re.findall(r"^Ran ", text, re.M)) != 1:
            return None
        counts = _counts(fields, True)
        parser = "unittest:1"
    else:
        counts = _counts(pytest[0].group(1), False)
        total = sum(v for k, v in (counts or {}).items() if k != "warnings")
        parser = "pytest:1"
    if counts is None or not total or (unit and sum(counts.values()) > total):
        return None
    failed = sum(counts.get(k, 0) for k in ("failures", "failed", "errors", "unexpected successes"))
    if bool(failed) != bool(exit_code):
        return None
    return {"parser": parser, "total": total, "fail_count": failed, "failed": int(exit_code != 0)}


def progress(previous, current):
    if not previous or not current or any(previous[k] != current[k] for k in ("suite", "parser", "total")):
        return None
    fields = ["failed", "fail_count"]
    if "lint_errors" in current and "lint_errors" in previous:
        fields.append("lint_errors")
    return tuple(current[k] for k in fields) < tuple(previous[k] for k in fields)


def observe(ctx, stage, rc, out, err, stats):
    if stage not in {"TEST", "LINT"}:
        return
    text = None if stats.get("stdout_truncated") or stats.get("stderr_truncated") else out + "\n" + err
    if stage == "LINT":
        errors = re.findall(r"(?im)^.*?\berror\b", text or "")
        ctx.lint_errors = max(int(rc != 0), len(errors)) if rc else 0
        return
    ctx.test_output = text
    ctx.metrics = parse_result(text, rc) if text is not None else None
    if ctx.metrics:
        ctx.metrics["suite"] = cmd_fingerprint([cmd_fingerprint(ctx.test_cmd), cmd_fingerprint(ctx.lint_cmd)])
        if ctx.lint_errors is not None:
            ctx.metrics["lint_errors"] = ctx.lint_errors


def reconcile(ctx, features):
    policy = ctx.state["policy"]
    last = policy.get("progress", {})
    current = ctx.metrics if features["stage"] in {"TEST", "LINT"} else None
    improved = progress(last.get("metrics"), current)
    stagnant = last.get("stagnant", 0) + 1 if improved is False else 0
    record = {"metrics": current, "stagnant": stagnant, "round": features["round"]}
    if improved is not None:
        features["measured"] = True
    action = "continue"
    if stagnant >= 2 and ctx.control.fix_loop_mode == "enforce":
        action = "stop" if last.get("rechecked") else "recheck"
        record["rechecked"] = True
    policy["progress"] = record
    ctx.sync_elapsed()
    ctx.store.save_run(ctx.state, audit={"stage": features["stage"], "event": "FIX_PROGRESS",
                                         "detail": record | {"action": action}})
    return action
