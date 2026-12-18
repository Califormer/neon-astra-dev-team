#!/usr/bin/env python3
"""Faceted + keyword search for skills.json, cli.json, and mcp.json."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


def tokenize(text):
    return TOKEN_RE.findall(text.lower())


def score_entry(entry, keywords):
    """Score strictly on name + brief; name hits always outweigh long kitchen-sink briefs."""
    query_str = " ".join(keywords).strip().lower()
    q_tokens = list(dict.fromkeys(tokenize(query_str)))
    if not q_tokens:
        return 0.0

    name_l = entry.get("name", "").lower()
    brief_l = entry.get("brief", "").lower()
    name_tokens = set(tokenize(name_l))
    brief_tokens = set(tokenize(brief_l))
    brief_norm = 1.0 + len(brief_l) / 200.0

    score = 10.0 if query_str == name_l else 0.0
    for tok in q_tokens:
        if tok in name_tokens:
            score += 6.0
        elif tok in name_l:
            score += 3.0
        if tok in brief_tokens:
            score += 1.5 / brief_norm
        elif tok in brief_l:
            score += 1.0 / brief_norm
    return score


def score_mcp_entry(entry, keywords):
    """Score strictly on name + families; name hits always outweigh family hits."""
    query_str = " ".join(keywords).strip().lower()
    q_tokens = list(dict.fromkeys(tokenize(query_str)))
    if not q_tokens:
        return 0.0

    name_l = entry.get("name", "").lower()
    name_tokens = set(tokenize(name_l))
    families = [f.lower() for f in (entry.get("families") or []) if isinstance(f, str)]
    family_set = set(families)
    family_tokens = {t for f in families for t in tokenize(f)}

    score = 10.0 if query_str == name_l else 0.0
    for tok in q_tokens:
        if tok in name_tokens:
            score += 6.0
        elif tok in name_l:
            score += 3.0
        if tok in family_set or tok in family_tokens:
            score += 2.0
        elif any(tok in f for f in families):
            score += 1.0
    return score


def format_facets(entries, dims):
    blocks = []
    for dim in dims:
        if dim == "family":
            counts = Counter(
                f for e in entries for f in set(e.get("families") or []) if isinstance(f, str) and f
            )
        else:
            counts = Counter(e.get(dim, "") for e in entries)
        lines = [f"[{dim}]"] + [f"{k}\t{counts[k]}" for k in sorted(counts)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Search skills.json, cli.json, or mcp.json index.")
    parser.add_argument("--kind", required=True, choices=("skills", "cli", "mcp"))
    parser.add_argument("--index-dir", default=str(Path(__file__).resolve().parent))
    parser.add_argument("--facets", action="store_true", help="List facet values and counts")
    parser.add_argument("--source", default=None, help="Filter skills/mcp by source")
    parser.add_argument("--domain", default=None, help="Filter skills by domain")
    parser.add_argument("--family", default=None, help="Filter mcp by family")
    parser.add_argument("--scope", default=None, help="Filter cli by scope")
    parser.add_argument("--cli-kind", dest="cli_kind", default=None, help="Filter cli by kind")
    parser.add_argument("keywords", nargs="*", help="Keywords matched against name + brief (or name + families for mcp)")
    args = parser.parse_args(argv)

    if args.kind == "skills" and (args.scope or args.cli_kind or args.family):
        print("Error: --scope/--cli-kind/--family do not apply to --kind skills (use --facets to inspect).", file=sys.stderr)
        return 2
    if args.kind == "cli" and (args.source or args.domain or args.family):
        print("Error: --source/--domain/--family do not apply to --kind cli (use --facets to inspect).", file=sys.stderr)
        return 2
    if args.kind == "mcp" and (args.domain or args.scope or args.cli_kind):
        print("Error: mcp has no domain/scope/cli-kind dimension (use --facets to see available dimensions).", file=sys.stderr)
        return 2

    index_path = Path(os.path.expanduser(args.index_dir)) / f"{args.kind}.json"
    if not index_path.is_file():
        print(f"Error: index file not found: {index_path}", file=sys.stderr)
        return 2
    entries = json.loads(index_path.read_text(encoding="utf-8"))

    dims = {
        "skills": ("source", "domain"),
        "cli": ("scope", "kind"),
        "mcp": ("source", "family"),
    }[args.kind]
    if args.facets:
        sys.stdout.write(format_facets(entries, dims))
        return 0

    filters = {
        "skills": [("source", args.source), ("domain", args.domain)],
        "cli": [("scope", args.scope), ("kind", args.cli_kind)],
        "mcp": [("source", args.source), ("family", args.family)],
    }[args.kind]
    for dim, val in filters:
        if val is None:
            continue
        valid_values = (
            {f for e in entries for f in (e.get("families") or []) if isinstance(f, str) and f}
            if dim == "family"
            else {e.get(dim) for e in entries}
        )
        if val not in valid_values:
            print(
                f"Error: invalid {dim} value '{val}' (run with --kind {args.kind} --facets to see valid values).",
                file=sys.stderr,
            )
            return 2

    filtered = [
        e
        for e in entries
        if all(
            val is None
            or (val in (e.get("families") or []) if dim == "family" else e.get(dim) == val)
            for dim, val in filters
        )
    ]

    scorer = score_mcp_entry if args.kind == "mcp" else score_entry
    if args.keywords:
        scored = [(scorer(e, args.keywords), e) for e in filtered]
        results = [e for s, e in sorted(scored, key=lambda x: (-x[0], x[1]["name"])) if s > 0]
    else:
        results = sorted(filtered, key=lambda e: e["name"])

    if not results:
        print("No matching entries found.", file=sys.stderr)
        return 0

    for e in results:
        if args.kind == "skills":
            print(f"{e['name']}\t{e['source']}\t{e['domain']}\t{e['brief']}")
        elif args.kind == "cli":
            print(f"{e['name']}\t{e['scope']}\t{e['kind']}\t{e['brief']}")
        else:
            print(f"{e['name']}\t{e['source']}\t{e['entries']}\t{','.join(e.get('families') or [])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())