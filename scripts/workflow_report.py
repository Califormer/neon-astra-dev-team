#!/usr/bin/env python3
"""Inspect runs, coordinate worktrees, export offline reports and manage human handoffs."""

from __future__ import annotations

if __package__:
    from .na_core._runtime_guard import assert_runtime_supported
else:
    from na_core._runtime_guard import assert_runtime_supported

assert_runtime_supported()

import argparse
import html
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

if __package__:
    from .na_core.backup import backup
    from .na_core.ledger import StateStore, load_audit_key
else:
    from na_core.backup import backup
    from na_core.ledger import StateStore, load_audit_key


SUMMARY = ("run_id", "status", "mode", "base_branch", "pre_merge_sha", "candidate_sha", "final_sha", "error")
CHECKPOINT = ("stage", "exit_code", "duration_ms", "commit_sha", "stdout_sha256")
AUDIT = ("ts", "stage", "event", "detail")
TERMINAL = {"DONE", "FAILED", "ROLLED_BACK", "DRY_RUN_DONE", "ROLLBACK_FAILED"}


def snapshot(args: argparse.Namespace, run_id: str, *, full: bool = False) -> dict[str, Any]:
    # Read-only StateStore isolates WAL snapshots. Reopen on every poll to see new commits.
    with StateStore(args.state_db, read_only=True, hmac_key=load_audit_key(args.audit_hmac_key_file),
                    audit_anchor_file=args.audit_anchor_file) as store:
        data = store.inspect_run(run_id, limit=-1 if full else 20)
    if not data:
        raise ValueError(f"run {run_id!r} not found")
    run = data["run"]
    return {
        **{key: run[key] for key in SUMMARY},
        "promoted_sha": run["promoted_sha"],
        "audit_status": data["audit_status"],
        "usage": run["usage"],
        "checkpoints": [{k: row.get(k) for k in CHECKPOINT} for row in data["checkpoints"]],
        "audit_log": data["audit_events"],
    }


def display(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def text_report(data: dict[str, Any]) -> str:
    lines = [f"{key}: {display(data[key])}" for key in SUMMARY]
    lines.append(f"audit_status: {data['audit_status']}")
    lines.append("usage: " + "  ".join(f"{k}={v}" for k, v in data["usage"].items()))
    for name, fields in (("checkpoints", CHECKPOINT), ("audit_log", AUDIT)):
        lines.append(name + ":")
        for row in data[name]:
            lines.append("  " + "  ".join(f"{k}={display(row[k])}" for k in fields))
    return "\n".join(lines)


CSS = """
:root{color-scheme:dark;background:#0c1218;color:#e9f2fa;font:16px/1.5 system-ui,sans-serif}
body{max-width:1120px;margin:auto;padding:clamp(16px,4vw,52px)}
header,dl,table{background:#141f29;border:1px solid #304151;border-radius:12px}
header{padding:20px;display:flex;gap:24px;flex-wrap:wrap;align-items:center}
h1,h2,dl{margin:0}h1{font-size:1.45rem;margin-right:auto}
h2{font-size:1.1rem;margin:28px 0 10px}
strong{color:#78e6c9;font-size:1.25rem;display:block}
dl{display:grid;grid-template-columns:auto 1fr;padding:16px;gap:8px 24px}
dt,th,small{color:#a7bdd0;font-size:.86rem}
dd,td{font:14px/1.5 ui-monospace,monospace;margin:0;white-space:pre-wrap}
table{width:100%;border-spacing:0;table-layout:fixed}
th,td{text-align:left;padding:12px;vertical-align:top}
td{border-top:1px solid #304151}
td:first-child,td:nth-child(3){color:#a2e8d7}
*{overflow-wrap:anywhere}
@media(max-width:760px){
header{gap:12px 24px}h1{width:100%}
dl,table,tbody,tr{display:block}dd+dt{margin-top:10px}
thead{display:none}tr+tr{border-top:1px solid #405669}
td{border:none;display:grid;grid-template-columns:7rem 1fr;padding:6px 12px;gap:8px}
td:before{content:attr(data-label);color:#a7bdd0;font:13px/1.6 system-ui,sans-serif}
}
"""


def html_report(data: dict[str, Any]) -> str:
    def escape(value: Any) -> str:
        return html.escape(display(value))

    def table(fields: tuple[str, ...], rows: list[dict[str, Any]]) -> str:
        if not rows:
            return "<p>None recorded</p>"
        headings = "".join(f'<th scope="col">{escape(key)}</th>' for key in fields)
        body = []
        for row in rows:
            cells = "".join(f'<td data-label="{escape(k)}">{escape(row[k])}</td>' for k in fields)
            body.append(f"<tr>{cells}</tr>")
        return f"<table><thead><tr>{headings}</tr></thead><tbody>{''.join(body)}</tbody></table>"

    summary = "".join(f"<dt>{escape(k)}</dt><dd>{escape(data[k])}</dd>" for k in SUMMARY)
    usage = data["usage"]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Workflow report · {escape(data["run_id"])}</title><style>{CSS}</style></head>
<body><header><h1>Workflow report</h1>
<div role="status">audit_status: {escape(data["audit_status"])}</div>
<div><small>Status</small><strong>{escape(data["status"])}</strong></div>
<div><small>Tokens</small><strong>{escape(usage["tokens"])}</strong></div>
<div><small>Cost (USD)</small><strong>{escape(usage["cost_usd"])}</strong></div></header>
<main><h2>Run summary</h2><dl>{summary}</dl>
<h2>Stage checkpoints</h2>{table(CHECKPOINT, data["checkpoints"])}
<h2>Audit trail</h2>{table(AUDIT, data["audit_log"])}</main></body></html>
"""


def write_html(out: Path, db: Path, report: str) -> None:
    if out.is_symlink():
        raise ValueError(f"refusing to overwrite symlink: {out}")
    ledger = db.resolve()
    if out.resolve() in {Path(f"{ledger}{suffix}") for suffix in ("", "-wal", "-shm", "-journal")}:
        raise ValueError("refusing to overwrite the workflow ledger")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Replace the directory entry atomically without following a swapped link or truncating a hard link.
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        page = Path(tmp) / "report.html"
        page.write_text(report, encoding="utf-8")
        page.replace(out)


def status(args: argparse.Namespace) -> None:
    run_id = args.run_id
    polls = 0
    while True:
        data = snapshot(args, run_id)
        run_id = data["run_id"]
        print(json.dumps(data, ensure_ascii=False) if args.json else text_report(data), flush=True)
        polls += 1
        if not args.watch or polls == args.max_polls:
            return
        if data["status"] in TERMINAL or data["status"].startswith("TRIPPED_"):
            return
        time.sleep(args.interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    cmd = commands.add_parser("backup", help="Create a verified online SQLite backup")
    cmd.add_argument("--db", "--state-db", type=Path, required=True)
    cmd.add_argument("--output", type=Path, required=True)
    cmd.add_argument("--anchor-path", "--audit-anchor-file", type=Path)
    cmd.add_argument("--anchor-output", type=Path)
    cmd.add_argument("--audit-hmac-key-file", type=Path)
    cmd.add_argument("--verify", action="store_true", help="Report successful mandatory integrity and audit checks")
    cmd.set_defaults(run_id=None)
    for name in ("status", "html", "pause", "take-over", "resume", "repair-anchor", "claim", "claims", "notice", "notices"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--state-db", type=Path, required=True)
        if name in ("status", "html"):
            cmd.add_argument("--run-id", default="latest")
        elif name in ("claims", "notices"):
            cmd.add_argument("--run-id", help="Limit results to one run")
            cmd.add_argument("--json", action="store_true")
            if name == "notices":
                cmd.add_argument("--topic")
        elif name in ("claim", "notice"):
            cmd.add_argument("--run-id", required=True)
            cmd.add_argument("--module", required=True)
            if name == "claim":
                cmd.add_argument("--path", action="append", required=True)
            else:
                cmd.add_argument("--topic", required=True)
                cmd.add_argument("--payload", required=True)
        else:
            cmd.add_argument("--run-id", required=True)
            cmd.add_argument("--reason")
        if name in ("status", "html", "pause", "take-over", "resume", "repair-anchor"):
            cmd.add_argument("--audit-hmac-key-file", type=Path)
            cmd.add_argument("--audit-anchor-file", type=Path)
        if name == "status":
            cmd.add_argument("--json", action="store_true")
            cmd.add_argument("--watch", action="store_true")
            cmd.add_argument("--interval", type=float, default=2.0)
            cmd.add_argument("--max-polls", type=int)
        elif name == "html":
            cmd.add_argument("--out", required=True, type=Path)
        elif name == "take-over":
            cmd.add_argument("--owner", required=True)
    args = parser.parse_args(argv)
    if args.run_id is not None and not args.run_id.strip():
        parser.error("--run-id must be non-empty")
    try:
        if args.action == "backup":
            backup(args.db, args.output, args.anchor_path, args.anchor_output, args.audit_hmac_key_file)
            if args.verify:
                print(f"Verified integrity and audit chains for {args.output}")
            return 0
        if args.action == "status":
            if not math.isfinite(args.interval) or args.interval < 0:
                parser.error("--interval must be finite and non-negative")
            if args.max_polls is not None and args.max_polls < 1:
                parser.error("--max-polls must be positive")
            status(args)
        elif args.action == "html":
            key = args.audit_hmac_key_file or os.environ.get("NA_AUDIT_HMAC_KEY_FILE")
            if any(path and args.out.resolve() == Path(path).expanduser().resolve()
                   for path in (key, args.audit_anchor_file)):
                raise ValueError("refusing to overwrite audit key or anchor")
            data = snapshot(args, args.run_id, full=True)
            write_html(args.out, args.state_db, html_report(data))
            print(f"audit_status: {data['audit_status']}")
        elif args.action in ("claim", "notice"):
            with StateStore(args.state_db) as store:
                if args.action == "claim":
                    store.claim_files(args.run_id, args.module, args.path)
                else:
                    store.post_notice(args.run_id, args.module, args.topic, args.payload)
        elif args.action in ("claims", "notices"):
            with StateStore(args.state_db, read_only=True) as store:
                rows = (store.list_claims(args.run_id) if args.action == "claims"
                        else store.list_notices(args.run_id, args.topic))
            if args.json:
                print(json.dumps(rows, ensure_ascii=False))
            else:
                for row in rows:
                    print("  ".join(f"{key}={value}" for key, value in row.items()))
        else:
            with StateStore(args.state_db, must_exist=True, hmac_key=load_audit_key(args.audit_hmac_key_file),
                            audit_anchor_file=args.audit_anchor_file) as store:
                if args.action == "repair-anchor":
                    changed = store.repair_audit_anchor(args.run_id)
                    print(f"{args.run_id} {'repaired' if changed else 'current'}")
                    return 0
                result = store.handoff(args.run_id, args.action, reason=args.reason, owner=getattr(args, "owner", None))
            print(f"{args.run_id} {result}")
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        print(f"workflow_report: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
