"""Verified online snapshots of a live workflow ledger."""
import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from .ledger_audit import AuditMixin, load_audit_key


class _Snapshot(AuditMixin):
    def __init__(self, anchor, key):
        self.audit_anchor_file = anchor
        self.hmac_key = key

    def verify(self, conn, records):
        self.conn = conn
        conn.row_factory = sqlite3.Row
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("backup integrity check failed")
        for (run_id,) in conn.execute("SELECT run_id FROM runs UNION SELECT run_id FROM audit_events"):
            if not self._chain_valid(run_id):
                raise ValueError(f"audit chain verification failed for {run_id}")
            if self.audit_anchor_file and not self._matches(self._anchor(run_id), records.get(run_id)):
                raise ValueError(f"anchor mismatch for {run_id}")


def _paths(db):
    return [db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm", "-journal"))]


def _temporary(stack, target):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
        path = Path(file.name)
    stack.callback(path.unlink, missing_ok=True)
    return path


def _publish(temp, target):
    with temp.open("rb") as file:
        os.fsync(file.fileno())
    os.replace(temp, target)
    directory = os.open(target.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def backup(db, output, anchor=None, anchor_output=None, key_file=None):
    if anchor_output and not anchor:
        raise ValueError("--anchor-output requires --anchor-path")
    db = db.expanduser().resolve(strict=True)
    anchor = anchor.expanduser() if anchor else None
    key_file = key_file or os.getenv("NA_AUDIT_HMAC_KEY_FILE")
    protected = _paths(db) + [Path(p).expanduser() for p in (anchor, key_file) if p]
    output = output.expanduser()
    if anchor:
        anchor_output = (anchor_output or Path(f"{output}.anchor.json")).expanduser()
    for target in (output, anchor_output):
        if target is None:
            continue
        if any(target.resolve() == p.resolve() or (target.exists() and p.exists() and target.samefile(p))
               for p in protected):
            raise ValueError("backup destination aliases protected file")
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError("backup destination must be a regular file")
        protected.extend(_paths(target))
    if any(p.exists() or p.is_symlink() for p in _paths(output)[1:]):
        raise ValueError("backup destination has SQLite sidecars")

    snapshot = _Snapshot(anchor, load_audit_key(key_file))
    with ExitStack() as stack:
        temp = _temporary(stack, output)
        anchor_temp = _temporary(stack, anchor_output) if anchor else None
        with snapshot._locked_anchors() as records:
            if anchor and not anchor.is_file():
                raise ValueError("missing external anchor")
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as live, \
                    closing(sqlite3.connect(temp)) as copy:
                live.backup(copy)
                snapshot.verify(copy, records)
            if anchor:
                anchor_temp.write_text(json.dumps(records, sort_keys=True), encoding="utf-8")
        if anchor:
            _publish(anchor_temp, anchor_output)
        _publish(temp, output)
