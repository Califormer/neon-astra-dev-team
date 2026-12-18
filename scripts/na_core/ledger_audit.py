"""Audit chain, anchors, handoffs and tamper seals."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from .util import (
    SQLITE_MAX_INT,
    clamp_sqlite_int,
    fmt_int,
    now_iso,
    read_private_file,
    safe_json_dumps,
    safe_utf8_text,
    strict_json_loads,
)

HANDOFF_STATUSES = {"PAUSED", "HUMAN_TAKEOVER"}


class HandoffRequested(Exception):
    def __init__(self, run_id: str, status: str) -> None:
        self.run_id = run_id
        self.status = status
        super().__init__(f"Run {run_id} is {status}. Use workflow_report.py resume before continuing.")


class LedgerTamperError(RuntimeError):
    """Raised when protected ledger tables (checkpoints, file_claims, policy) are mutated outside the orchestrator."""


def load_audit_key(path: str | Path | None = None) -> bytes | None:
    if path is None:
        path = os.environ.get("NA_AUDIT_HMAC_KEY_FILE")
    if path is None:
        return None
    key = read_private_file(path)
    if not key:
        raise ValueError("empty audit HMAC key file")
    if len(key) < 32:
        raise ValueError("audit HMAC key requires at least 32 bytes")
    return key


def _digest(value: Any, hmac_key: bytes | None = None) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=lambda b: {"blob": b.hex()})
    if hmac_key is not None:
        return hmac.new(hmac_key, encoded.encode(), hashlib.sha256).hexdigest()
    return hashlib.sha256(encoded.encode()).hexdigest()


def event_hash(row: sqlite3.Row, previous: str, hmac_key: bytes | None = None) -> str:
    return _digest([previous, {k: row[k] for k in row.keys() if k not in ("prev_hash", "event_hash")}], hmac_key)


def _read_anchors(path: Path) -> dict:
    anchors = strict_json_loads(path.read_text(encoding="utf-8"))
    if not isinstance(anchors, dict):
        raise ValueError("invalid audit anchor file")
    return anchors


def _write_anchors(path: Path, anchors: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as file:
        temp = Path(file.name)
        try:
            json.dump(anchors, file, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temp, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


_HANDOFF_EVENTS = {"HUMAN_PAUSE": "PAUSED", "HUMAN_TAKEOVER": "HUMAN_TAKEOVER", "HUMAN_RESUME": "RESUMABLE"}


class _Seal(NamedTuple):
    protected: str
    status: str
    updated_at: str
    count: int
    head: str
    events: str


class AuditMixin:
    def _audit_rows(self, run_id: str) -> sqlite3.Cursor:
        return self.conn.execute("SELECT * FROM audit_events WHERE run_id=? ORDER BY id", (run_id,))

    def _anchor(self, run_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT audit_count, audit_head, audit_chain_alg FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _matches(anchor: dict, record: Any) -> bool:
        return (isinstance(record, dict) and type(record.get("audit_count")) is int
                and all(record.get(k) == v for k, v in anchor.items()))

    @contextmanager
    def _locked_anchors(self):
        path = self.audit_anchor_file
        if not path:
            yield {}
            return
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            try:
                records = _read_anchors(path)
            except FileNotFoundError:
                if path.is_symlink():
                    raise
                records = {}
            yield records
        finally:
            os.close(directory)

    def _publish(self, records, run_id, anchor):
        records[run_id] = {**anchor, "updated_at": now_iso()}
        _write_anchors(self.audit_anchor_file, records)

    def _recover_anchor(self, run_id, head, records):
        """Called with directory and DB locks held after checking the complete chain."""
        count = head["audit_count"]
        if run_id not in records:
            valid = count == 1 or (count == 0 and head["audit_chain_alg"] == "sha256")
        else:
            previous = records[run_id]
            if self._matches(head, previous):
                return False
            last = self.conn.execute(
                "SELECT prev_hash FROM audit_events WHERE run_id=? ORDER BY id DESC LIMIT 1", (run_id,)
            ).fetchone()
            valid = last and (count > 1 or head["audit_chain_alg"] == "sha256") and self._matches({
                "audit_count": count - 1, "audit_head": last[0], "audit_chain_alg": head["audit_chain_alg"],
            }, previous)
        if not valid:
            raise LedgerTamperError("LEDGER_TAMPER_DETECTED: external anchor mismatch")
        self._publish(records, run_id, head)
        return True

    def repair_audit_anchor(self, run_id: str) -> bool:
        """Re-publish a verified committed event for this run only."""
        if not self.audit_anchor_file or self.read_only:
            raise ValueError("repair requires a writable store and --audit-anchor-file")
        with self._lock, self._locked_anchors() as records, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self._chain_valid(run_id):
                raise LedgerTamperError("LEDGER_TAMPER_DETECTED: invalid audit chain or key")
            return self._recover_anchor(run_id, self._anchor(run_id), records)

    @contextmanager
    def _audit_transaction(self, run_id: str):
        with self._lock, self._locked_anchors() as records:
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                before = self._anchor(run_id)
                if before and (self.audit_anchor_file or run_id not in self._seals) and not self._chain_valid(run_id):
                    raise LedgerTamperError("LEDGER_TAMPER_DETECTED: invalid audit chain or key")
                if before and self.audit_anchor_file:
                    self._recover_anchor(run_id, before, records)
                elif not before and run_id in records:
                    raise LedgerTamperError("LEDGER_TAMPER_DETECTED: missing anchored run")
                yield
                if self.hmac_key and not before and self._anchor(run_id)["audit_count"] == 0:
                    self._insert_audit_unlocked(run_id, "INIT", "AUDIT_STARTED")
                if self.audit_anchor_file:
                    after = self._anchor(run_id)
            if self.audit_anchor_file and after != before:
                self._publish(records, run_id, after)

    def _chain_valid(self, run_id: str, hmac_key: bytes | None = None) -> bool:
        key = self.hmac_key if hmac_key is None else hmac_key
        anchor = self._anchor(run_id)
        if not anchor or anchor["audit_chain_alg"] != ("hmac-sha256" if key else "sha256"):
            return False
        count, previous = 0, ""
        for count, row in enumerate(self._audit_rows(run_id), 1):
            if row["prev_hash"] != previous or row["event_hash"] != event_hash(row, previous, key):
                return False
            previous = row["event_hash"]
        if key and not count:
            return False
        return (anchor["audit_count"], anchor["audit_head"]) == (count, previous)

    @contextmanager
    def _read_snapshot(self):
        # Inspection and verification must see the same run and audit rows.
        with self._lock:
            if self.conn.in_transaction:
                yield
            else:
                with self.conn:
                    self.conn.execute("BEGIN")
                    yield

    def verify_audit_chain(self, run_id: str, hmac_key: bytes | None = None) -> bool:
        """Check all links and the separate run anchor, including tail truncation."""
        if hmac_key is not None and len(hmac_key) < 32:
            raise ValueError("audit HMAC key requires at least 32 bytes")
        with self._read_snapshot():
            if not self._chain_valid(run_id, hmac_key):
                return False
            if self.audit_anchor_file:
                try:
                    records = _read_anchors(self.audit_anchor_file)
                except (FileNotFoundError, ValueError):
                    return False
                return self._matches(self._anchor(run_id), records.get(run_id))
            return True

    def _snapshot(self, run_id: str) -> _Seal:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        run = dict(row) if row else {}
        controls = [run.pop(k, None) for k in ("status", "updated_at", "audit_count", "audit_head")]
        checkpoints = self.conn.execute("SELECT * FROM step_checkpoints WHERE run_id=? ORDER BY stage", (run_id,))
        claims = self.conn.execute("SELECT * FROM file_claims WHERE run_id=? ORDER BY path", (run_id,))
        protected = _digest([run, list(map(tuple, checkpoints)), list(map(tuple, claims))])
        return _Seal(protected, *controls, _digest(list(map(tuple, self._audit_rows(run_id)))))

    def integrity_digest(self, run_id: str) -> str:
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            return _digest(self._snapshot(run_id))

    def arm_tamper_seal(self, run_id: str) -> str:
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            if not self._chain_valid(run_id):
                raise LedgerTamperError(f"LEDGER_TAMPER_DETECTED: invalid audit chain for run {run_id}")
            self._seals[run_id] = self._snapshot(run_id)
            return _digest(self._seals[run_id])

    def disarm_tamper_seal(self, run_id: str) -> None:
        with self._lock:
            self._seals.pop(run_id, None)

    def _refresh_seal(self, run_id: str) -> None:
        if run_id in self._seals:
            self._seals[run_id] = self._snapshot(run_id)

    def _handoff_only(self, run_id: str, old: _Seal, new: _Seal) -> bool:
        # Only a valid append to the sealed prefix may explain a changed status.
        if new.protected != old.protected or not self._chain_valid(run_id) or new.count <= old.count:
            return False
        status = old.status
        rows = self.conn.execute(
            "SELECT * FROM audit_events WHERE run_id=? ORDER BY id LIMIT -1 OFFSET ?", (run_id, old.count)
        )
        previous = old.head
        for row in rows:
            event = row["event"]
            if row["prev_hash"] != previous or event not in _HANDOFF_EVENTS:
                return False
            detail = json.loads(row["detail_json"] or "null")
            if not isinstance(detail, dict) or detail.get("previous_status") != status:
                return False
            if event == "HUMAN_RESUME" and status not in HANDOFF_STATUSES:
                return False
            if event == "HUMAN_TAKEOVER" and not detail.get("owner"):
                return False
            status, previous = _HANDOFF_EVENTS[event], row["event_hash"]
        return new.status == status and new.updated_at == row["ts"]

    def _verify_tamper_seal_unlocked(self, run_id: str, where: str = "ledger") -> None:
        expected = self._seals.get(run_id)
        if expected is None:
            return
        actual = self._snapshot(run_id)
        if actual == expected:
            return
        if self._handoff_only(run_id, expected, actual):
            self._seals[run_id] = actual
            return
        raise LedgerTamperError(f"LEDGER_TAMPER_DETECTED at {where}: protected ledger changed for run {run_id}")

    def verify_tamper_seal(self, run_id: str, where: str = "ledger") -> None:
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            self._verify_tamper_seal_unlocked(run_id, where=where)

    def _insert_audit_unlocked(
        self,
        run_id: str,
        stage: str,
        event: str,
        *,
        exit_code: int | None = None,
        timed_out: bool = False,
        duration_ms: int | None = None,
        tokens: int = 0,
        cost_usd: float = 0.0,
        head: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> str:
        raw_tokens = int(tokens)
        clamped_tokens = clamp_sqlite_int(raw_tokens)
        eff_detail = dict(detail) if detail else None
        if raw_tokens > SQLITE_MAX_INT:
            eff_detail = dict(eff_detail or {})
            eff_detail["raw_tokens_overflow"] = fmt_int(raw_tokens)
        ts = now_iso()
        cursor = self.conn.execute(
            """
            INSERT INTO audit_events
            (run_id, ts, stage, event, exit_code, timed_out, duration_ms, tokens, cost_usd, head, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                ts,
                safe_utf8_text(stage),
                event,
                exit_code,
                1 if timed_out else 0,
                clamp_sqlite_int(duration_ms) if duration_ms is not None else None,
                clamped_tokens,
                cost_usd,
                head,
                safe_json_dumps(eff_detail) if eff_detail else None,
            ),
        )
        previous = self.conn.execute("SELECT audit_head FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
        row = self.conn.execute("SELECT * FROM audit_events WHERE id=?", (cursor.lastrowid,)).fetchone()
        self._link_event(row, previous, self.hmac_key)
        return ts

    def _link_event(self, row: sqlite3.Row, previous: str, key: bytes | None = None) -> str:
        digest = event_hash(row, previous, key)
        self.conn.execute("UPDATE audit_events SET prev_hash=?, event_hash=? WHERE id=?",
                          (previous, digest, row["id"]))
        self.conn.execute("UPDATE runs SET audit_head=?, audit_count=audit_count+1 WHERE run_id=?",
                          (digest, row["run_id"]))
        return digest
