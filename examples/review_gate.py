#!/usr/bin/env python3
"""Review a candidate using Git objects and the runner's verification receipt."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def check_evidence(base, candidate):
    path = os.environ.get("NA_VERIFICATION_EVIDENCE_PATH")
    if not path:
        return "MISSING_EVIDENCE"
    try:
        source = Path(path).resolve(strict=True)
        if source.is_relative_to(Path.cwd()):
            return "IN_TREE_EVIDENCE"
        receipt = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "MISSING_EVIDENCE"
    except (OSError, ValueError):
        return "INVALID_EVIDENCE"
    if not isinstance(receipt, dict) or receipt.get("passed") is not True or receipt.get("exit_code") != 0:
        return "INVALID_EVIDENCE"
    if (receipt.get("candidate_sha") != candidate or receipt.get("base_sha") != base
            or not receipt.get("run_id") or receipt["run_id"] != os.getenv("NA_RUN_ID")):
        return "STALE_EVIDENCE"
    return None


def review(args):
    base, candidate = (os.getenv(key, "") for key in ("NA_BASE_SHA", "NA_CANDIDATE_SHA"))
    if not all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha) for sha in (base, candidate)):
        return ["INVALID_SHA"]
    prefixes = tuple(args.protected_prefix or [".github/workflows/", "SECURITY.md"])
    try:
        diff = subprocess.check_output([
            "git", "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv",
            "--no-renames", "--numstat", "-z", base, candidate, "--",
        ])
    except (OSError, subprocess.CalledProcessError):
        return ["DIFF_ERROR"]
    reasons = []
    lines = 0
    for record in diff.split(b"\0")[:-1]:
        added, removed, path = record.split(b"\t", 2)
        if os.fsdecode(path).startswith(prefixes) and "PROTECTED_PATH" not in reasons:
            reasons.append("PROTECTED_PATH")
        if added == b"-":
            if "BINARY_DIFF" not in reasons:
                reasons.append("BINARY_DIFF")
        else:
            lines += int(added) + int(removed)
    if lines > args.max_diff_lines:
        reasons.append("DIFF_TOO_LARGE")
    if error := check_evidence(base, candidate):
        reasons.append(error)
    return reasons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protected-prefix", action="append", help="repeat to replace the defaults")
    parser.add_argument("--max-diff-lines", type=int, default=500)
    reasons = review(parser.parse_args())
    print(json.dumps({"verdict": "BLOCKED" if reasons else "PASS", "reason_codes": reasons,
                      "findings": [{"code": code} for code in reasons],
                      "summary": ", ".join(reasons) or "Diff and verification receipt accepted"}))
    return 1 if reasons else 0


if __name__ == "__main__":
    sys.exit(main())
