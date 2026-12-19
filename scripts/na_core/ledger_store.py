"""Repository lock and SQLite workflow persistence."""

from __future__ import annotations

import fcntl
import json
import math
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any

from .guards import claims_overlap, normalize_claim_path, repo_ignorecase
from .ledger_audit import (
    _HANDOFF_EVENTS,
    HANDOFF_STATUSES,
    AuditMixin,
    LedgerTamperError,
    HandoffRequested,
    _Seal,
)
from .ledger_schema import SCHEMA_SQL, SchemaMixin
from .util import (
    SQLITE_MAX_INT,
    build_input_sha,
    clamp_sqlite_int,
    decode_os_str,
    now_iso,
    safe_json_dumps,
    safe_utf8_text,
    strict_json_loads,
    validate_limits,
)


def _review_telemetry(detail):
    return {key: detail[key] for key in ("runner_isolation", "codex_sandbox_bypass") if key in detail}


def _legacy_output(stage: str, output_sha: str | None) -> tuple[str | None, str | None]:
    if output_sha and stage in {"DESIGN", "BASELINE"}:
        commit, _, digest = output_sha.partition(":")
        return commit, digest or None
    return output_sha, None


class RepoLock:
    """Exclusive non-blocking flock anchored on git-common-dir (safe across linked worktrees)."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fh: Any = None

    def __enter__(self) -> "RepoLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._fh.close()
            self._fh = None
            raise RuntimeError(f"Another workflow_runner instance holds lock: {self.lock_path}") from exc
        return self

    def __exit__(self, *_: Any) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None


class FileClaimConflict(ValueError):
    """Another module owns a requested path in this run."""


class StateStore(AuditMixin, SchemaMixin):
    """Single-file SQLite WAL ledger with atomic stage+usage+audit transactions."""

    def __init__(self, db_path: Path, *, read_only: bool = False, must_exist: bool = False,
                 hmac_key: bytes | None = None, audit_anchor_file: str | Path | None = None) -> None:
        if hmac_key is not None and len(hmac_key) < 32:
            raise ValueError("audit HMAC key requires at least 32 bytes")
        self.read_only = read_only
        self.hmac_key = hmac_key
        self.audit_anchor_file = Path(audit_anchor_file).expanduser() if audit_anchor_file is not None else None
        self.db_path = db_path
        self._lock = threading.RLock()
        self._seals: dict[str, _Seal] = {}
        self._ro_tmpdir: tempfile.TemporaryDirectory[str] | None = None
        if read_only:
            resolved_ro = db_path.resolve()
            wal_path = Path(f"{resolved_ro}-wal")
            shm_path = Path(f"{resolved_ro}-shm")
            # P1-03: Copy into isolated temp dir whenever ANY WAL/SHM sidecar exists so source files are never mutated
            if wal_path.exists() or shm_path.exists():
                self._ro_tmpdir = tempfile.TemporaryDirectory(prefix="na-ro-inspect-")
                try:
                    tmp_dir = Path(self._ro_tmpdir.name)
                    tmp_db = tmp_dir / resolved_ro.name
                    shutil.copyfile(resolved_ro, tmp_db)
                    if wal_path.exists():
                        shutil.copyfile(wal_path, Path(f"{tmp_db}-wal"))
                    self.conn = sqlite3.connect(str(tmp_db), timeout=10.0, check_same_thread=False)
                    self.conn.row_factory = sqlite3.Row
                    self.conn.execute("PRAGMA query_only=ON")
                except Exception:
                    self._ro_tmpdir.cleanup()
                    self._ro_tmpdir = None
                    raise
                return
            uri = f"{resolved_ro.as_uri()}?mode=ro&immutable=1"
            self.conn = sqlite3.connect(uri, uri=True, timeout=10.0, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            return
        existed = db_path.exists() and db_path.stat().st_size > 0
        if must_exist and not existed:
            raise RuntimeError(f"corrupted or missing ledger database: {db_path}")
        if not existed:
            orphan_sc = [
                s for s in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm"), Path(f"{db_path}-journal"))
                if s.exists() or s.is_symlink()
            ]
            if orphan_sc:
                raise RuntimeError(
                    f"refusing to initialize state database with pre-existing orphan sidecar files: {', '.join(str(s) for s in orphan_sc)}"
                )
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA synchronous=FULL" if self.audit_anchor_file else "PRAGMA synchronous=NORMAL")
            if existed:
                self._migrate_schema()
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA_SQL)
        except Exception:
            self.conn.close()
            raise

    def close(self) -> None:
        try:
            self.conn.close()
        finally:
            if self._ro_tmpdir is not None:
                self._ro_tmpdir.cleanup()
                self._ro_tmpdir = None

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def journal_mode(self) -> str:
        with self._lock:
            row = self.conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def cached_decision(self, key: str, now: float) -> sqlite3.Row | None:
        with self._lock, self.conn:
            return self.conn.execute(
                """UPDATE control_decisions SET hit_count=hit_count+1
                   WHERE cache_key=? AND layer='L2' AND expires_at>?
                   RETURNING action, payload_json""", (key, now)
            ).fetchone()

    def save_decision(self, key: str, run_id: str, gate: str, layer: str, action: str,
                      payload: str, now: float, expires: float) -> None:
        with self._lock, self.conn:
            # Retain superseded observations for counterfactual replay.
            self.conn.execute(
                "UPDATE control_decisions SET cache_key=cache_key || ':' || rowid WHERE cache_key=?", (key,)
            )
            self.conn.execute(
                """INSERT INTO control_decisions
                   (cache_key, run_id, gate, layer, action, payload_json, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (key, run_id, gate, layer, action, payload, now, expires)
            )

    def claim_files(self, run_id: str, module: str, paths: list[str], *, case_insensitive: bool | None = None) -> None:
        normalized = [normalize_claim_path(p) for p in paths]
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            now = now_iso()
            if case_insensitive is None:
                row = self.conn.execute("SELECT repo FROM runs WHERE run_id=?", (run_id,)).fetchone()
                case_insensitive = bool(row and repo_ignorecase(Path(row["repo"])))
            existing = [
                (str(row["path"]), str(row["module"]))
                for row in self.conn.execute(
                    "SELECT path, module FROM file_claims WHERE run_id=?", (run_id,)
                ).fetchall()
            ]
            for norm in normalized:
                exact_self = False
                for ex_path, ex_mod in existing:
                    try:
                        ex_norm = normalize_claim_path(ex_path)
                    except ValueError:
                        ex_norm = ex_path
                    if ex_mod != module and claims_overlap(norm, ex_norm, case_insensitive=case_insensitive):
                        raise FileClaimConflict(
                            f"{norm!r} conflicts with {ex_path!r} claimed by {ex_mod!r} in run {run_id}"
                        )
                    if ex_mod == module and (ex_norm == norm or case_insensitive and ex_norm.casefold() == norm.casefold()):
                        exact_self = True
                if not exact_self:
                    self.conn.execute(
                        "INSERT INTO file_claims (run_id, module, path, claimed_at) VALUES (?, ?, ?, ?)",
                        (run_id, module, norm, now),
                    )
                    existing.append((norm, module))

    def list_claims(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM file_claims WHERE (? IS NULL OR run_id=?) ORDER BY run_id, path",
                (run_id, run_id),
            )
            return [dict(row) for row in rows]

    def post_notice(self, run_id: str, module: str, topic: str, payload: str) -> int:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT INTO interface_notices (run_id, module, topic, payload, created_at) VALUES (?, ?, ?, ?, ?)",
                (run_id, module, topic, payload, now_iso()),
            )
            return cursor.lastrowid

    def list_notices(self, run_id: str | None = None, topic: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM interface_notices WHERE (? IS NULL OR run_id=?) AND (? IS NULL OR topic=?) ORDER BY id",
                (run_id, run_id, topic, topic),
            )
            return [dict(row) for row in rows]

    def handoff(self, run_id: str, action: str, *, reason: str | None = None, owner: str | None = None) -> str:
        event = {"pause": "HUMAN_PAUSE", "take-over": "HUMAN_TAKEOVER", "resume": "HUMAN_RESUME"}[action]
        status = _HANDOFF_EVENTS[event]
        with self._audit_transaction(run_id):
            row = self.conn.execute("SELECT status, current_stage, policy_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row:
                raise ValueError(f"run {run_id!r} not found")
            previous = row["status"]
            if previous == "AWAITING_APPROVAL" or strict_json_loads(row["policy_json"]).get("pending_approval"):
                raise ValueError("bound checkpoint requires --resume and --approve-checkpoint")
            if previous in {"DONE", "ROLLED_BACK"} or (action == "resume" and previous not in HANDOFF_STATUSES):
                raise ValueError(f"cannot {action} run {run_id} in state {previous}")
            detail = {"reason": reason, "previous_status": previous}
            if action == "take-over":
                if not owner or not owner.strip():
                    raise ValueError("take-over requires a non-empty owner")
                detail["owner"] = owner
            ts = self._insert_audit_unlocked(run_id, row["current_stage"], event, detail=detail)
            self.conn.execute("UPDATE runs SET status=?, updated_at=? WHERE run_id=?", (status, ts, run_id))
        return status

    def _check_handoff_unlocked(self, run_id: str) -> None:
        row = self.conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row and row["status"] in HANDOFF_STATUSES:
            raise HandoffRequested(run_id, row["status"])

    def check_handoff(self, run_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("BEGIN")
            self._verify_tamper_seal_unlocked(run_id, "handoff")
            self._check_handoff_unlocked(run_id)

    transition_limit = None

    def transition_count(self, run_id):
        return self.conn.execute(
            "SELECT COUNT(*) FROM audit_events WHERE run_id=? AND event IN ('STEP_START','GRAPH_EDGE')",
            (run_id,)).fetchone()[0]

    def admit_iteration(self, run_id: str, stage: str, limit: int, *, preview: bool = False) -> bool:
        """Atomically admit one uncached invocation, including across parallel builds and retries."""
        with self._audit_transaction(run_id):
            self._verify_tamper_seal_unlocked(run_id, "admit_iteration")
            self._check_handoff_unlocked(run_id)
            if self.transition_limit and self.transition_count(run_id) >= self.transition_limit:
                return False
            if limit and self.conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE run_id=? AND event='STEP_START'", (run_id,)
            ).fetchone()[0] >= limit:
                return False
            if not preview:
                self._insert_audit_unlocked(run_id, stage, "STEP_START")
                self._refresh_seal(run_id)
            return True

    def _upsert_run_unlocked(self, state: dict[str, Any]) -> None:
        state["updated_at"] = now_iso()
        raw_toks = int(state["usage"]["tokens"])
        if raw_toks > SQLITE_MAX_INT:
            state.setdefault("policy", {})["token_overflow"] = True
        toks_clamped = clamp_sqlite_int(raw_toks)
        elapsed_clamped = clamp_sqlite_int(int(state.get("elapsed_ms", 0)))
        err_safe = safe_utf8_text(state["error"]) if isinstance(state.get("error"), str) else state.get("error")
        self.conn.execute(
            """
            INSERT INTO runs (
                run_id, schema_version, mode, repo, base_branch, pre_merge_sha, candidate_sha, promoted_sha,
                final_sha, modules_json, query, status, current_stage, worktrees_json, integration_worktree_json,
                capability_discovery_json, tokens_used, cost_usd, elapsed_ms, limits_json, policy_json,
                resumed_count, merge_conflicts_json, rollback_json, error, started_at, updated_at, audit_chain_alg
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                pre_merge_sha=excluded.pre_merge_sha,
                candidate_sha=excluded.candidate_sha,
                promoted_sha=excluded.promoted_sha,
                final_sha=excluded.final_sha,
                -- An already running command may finish its checkpoint during handoff.
                status=CASE WHEN runs.status IN ('PAUSED','HUMAN_TAKEOVER') THEN runs.status ELSE excluded.status END,
                current_stage=excluded.current_stage,
                worktrees_json=excluded.worktrees_json,
                integration_worktree_json=excluded.integration_worktree_json,
                capability_discovery_json=excluded.capability_discovery_json,
                tokens_used=excluded.tokens_used,
                cost_usd=excluded.cost_usd,
                elapsed_ms=excluded.elapsed_ms,
                limits_json=excluded.limits_json,
                policy_json=excluded.policy_json,
                resumed_count=excluded.resumed_count,
                merge_conflicts_json=excluded.merge_conflicts_json,
                rollback_json=excluded.rollback_json,
                error=excluded.error,
                updated_at=excluded.updated_at
            """,
            (
                state["run_id"],
                state["schema_version"],
                state["mode"],
                safe_utf8_text(state["repo"]),
                safe_utf8_text(state["base_branch"]),
                state["pre_merge_sha"],
                state.get("candidate_sha"),
                state.get("promoted_sha"),
                state.get("final_sha"),
                safe_json_dumps(state["modules"]),
                safe_utf8_text(state["query"]),
                state["status"],
                safe_utf8_text(state["current_stage"]),
                safe_json_dumps(state["worktrees"]),
                safe_json_dumps(state["integration_worktree"])
                if state.get("integration_worktree") is not None
                else None,
                safe_json_dumps(state["capability_discovery"])
                if state.get("capability_discovery") is not None
                else None,
                toks_clamped,
                float(state["usage"]["cost_usd"]),
                elapsed_clamped,
                safe_json_dumps(state["limits"]),
                safe_json_dumps(state["policy"]),
                int(state.get("resumed_count", 0)),
                safe_json_dumps(state["merge_conflicts"])
                if state.get("merge_conflicts") is not None
                else None,
                safe_json_dumps(state["rollback"])
                if state.get("rollback") is not None
                else None,
                err_safe,
                state["started_at"],
                state["updated_at"],
                "hmac-sha256" if self.hmac_key else "sha256",
            ),
        )

    def save_run(
        self,
        state: dict[str, Any],
        *,
        audit: dict[str, Any] | None = None,
        mutate_state: Any = None,
    ) -> None:
        with self._audit_transaction(state["run_id"]):
            self._verify_tamper_seal_unlocked(state["run_id"], where="save_run")
            self._check_handoff_unlocked(state["run_id"])
            if mutate_state is not None:
                mutate_state()
            self._upsert_run_unlocked(state)
            if audit:
                self._insert_audit_unlocked(state["run_id"], **audit)
            self._refresh_seal(state["run_id"])

    def commit_stage_completion(
        self,
        state: dict[str, Any],
        stage: str,
        *,
        exit_code: int = 0,
        duration_ms: int = 0,
        input_sha: str | None = None,
        output_sha: str | None = None,
        commit_sha: str | None = None,
        stdout_sha256: str | None = None,
        cmd_fingerprint: str = "NONE",
        skipped_noop: bool = False,
        audit: dict[str, Any] | None = None,
        mutate_state: Any = None,
    ) -> dict[str, Any]:
        if commit_sha is None and output_sha is not None:
            commit_sha, stdout_sha256 = _legacy_output(stage, output_sha)
        ts = now_iso()
        entry = {
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "input_sha": input_sha,
            "output_sha": commit_sha,
            "commit_sha": commit_sha,
            "stdout_sha256": stdout_sha256,
            "cmd_fingerprint": cmd_fingerprint,
            "skipped_noop": skipped_noop,
            "ts": ts,
        }
        if stage == "REVIEW" and audit and audit.get("detail"):
            entry.update(_review_telemetry(audit["detail"]))
        stage_safe = safe_utf8_text(stage)
        in_safe = safe_utf8_text(input_sha) if isinstance(input_sha, str) else input_sha
        commit_safe = safe_utf8_text(commit_sha) if commit_sha is not None else None
        fp_safe = safe_utf8_text(cmd_fingerprint) if isinstance(cmd_fingerprint, str) else cmd_fingerprint
        with self._audit_transaction(state["run_id"]):
            self._verify_tamper_seal_unlocked(state["run_id"], where=f"commit_stage:{stage}")
            if mutate_state is not None:
                mutate_state()
            self.conn.execute(
                """
                INSERT OR REPLACE INTO step_checkpoints
                (run_id, stage, exit_code, duration_ms, input_sha, output_sha, commit_sha, stdout_sha256,
                 cmd_fingerprint, skipped_noop, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (state["run_id"], stage_safe, exit_code, clamp_sqlite_int(duration_ms), in_safe,
                 commit_safe, commit_safe, stdout_sha256, fp_safe, int(skipped_noop), ts),
            )
            if exit_code == 0:
                state["completed_stages"][stage] = entry
            self._upsert_run_unlocked(state)
            if audit:
                self._insert_audit_unlocked(state["run_id"], **audit)
            self._refresh_seal(state["run_id"])
        return entry

    def invalidate_stages(self, state: dict[str, Any], stages: list[str]) -> None:
        if not stages:
            return
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self._verify_tamper_seal_unlocked(state["run_id"], where="invalidate_stages")
            self._check_handoff_unlocked(state["run_id"])
            for st in stages:
                st_safe = safe_utf8_text(st)
                self.conn.execute("DELETE FROM step_checkpoints WHERE run_id = ? AND stage = ?", (state["run_id"], st_safe))
                state["completed_stages"].pop(st, None)
                state["completed_stages"].pop(st_safe, None)
            self._upsert_run_unlocked(state)
            self._refresh_seal(state["run_id"])

    def load_run(self, run_id: str | None = None) -> dict[str, Any] | None:
        if run_id and run_id != "latest":
            try:
                run_id.encode("utf-8")
            except UnicodeEncodeError:
                return None
        with self._lock:
            table = self._validate_schema_unlocked()
            self.conn.execute("BEGIN")
            try:
                if not run_id or run_id == "latest":
                    row = self.conn.execute("SELECT * FROM runs ORDER BY updated_at DESC LIMIT 1").fetchone()
                else:
                    row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                if row is None:
                    self.conn.execute("COMMIT")
                    return None
                stage_rows = self.conn.execute(
                    f"SELECT * FROM {table} WHERE run_id = ?", (row["run_id"],)
                ).fetchall()
                self.conn.execute("COMMIT")
            except Exception:
                try:
                    self.conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        return self._hydrate_run_row(row, stage_rows)

    @staticmethod
    def _validate_run_columns(row):
        for scol in (
            "run_id", "schema_version", "mode", "repo", "base_branch", "pre_merge_sha",
            "query", "status", "current_stage", "started_at", "updated_at",
        ):
            sval = row[scol]
            if not isinstance(sval, str):
                raise RuntimeError(f"corrupted ledger: runs.{scol} must be TEXT, got {type(sval).__name__}")
        for opt_scol in ("candidate_sha", "promoted_sha", "final_sha", "error"):
            oval = row[opt_scol]
            if oval is not None and not isinstance(oval, str):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: runs.{opt_scol} must be TEXT or NULL, got {type(oval).__name__}")

    @staticmethod
    def _hydrate_completed_stages(row, stage_rows):
        stages: dict[str, Any] = {}
        for sr in stage_rows:
            if not isinstance(sr["stage"], str):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: completed_stages.stage must be TEXT")
            ec = sr["exit_code"]
            # Failed checks are evidence, never resumable completions.
            if sr["stage"] in ("CLARIFY", "LINT", "TEST", "QA") and type(ec) is int and ec != 0:
                continue
            if isinstance(ec, bool) or not isinstance(ec, int) or ec != 0:
                raise RuntimeError(
                    f"corrupted ledger in run {row['run_id']}: completed_stages[{sr['stage']!r}] has non-zero exit_code={ec!r}"
                )
            dms = sr["duration_ms"]
            if isinstance(dms, bool) or not isinstance(dms, int) or dms < 0:
                raise RuntimeError(
                    f"corrupted ledger in run {row['run_id']}: completed_stages[{sr['stage']!r}] invalid duration_ms={dms!r}"
                )
            checkpoint = dict(sr)
            for st_col in ("input_sha", "output_sha", "commit_sha", "stdout_sha256", "cmd_fingerprint", "ts"):
                stv = checkpoint.get(st_col)
                if stv is not None and not isinstance(stv, str):
                    raise RuntimeError(
                        f"corrupted ledger in run {row['run_id']}: completed_stages[{sr['stage']!r}].{st_col} must be TEXT or NULL"
                    )
            commit = checkpoint.get("commit_sha")
            digest = checkpoint.get("stdout_sha256")
            stage = sr["stage"]
            input_sha = sr["input_sha"]
            if commit is None and sr["output_sha"] is not None:
                commit, digest = _legacy_output(stage, sr["output_sha"])
                if stage.startswith("BUILD:") and input_sha and ":" in input_sha:
                    input_sha = build_input_sha(*input_sha.split(":", 1))
            stages[stage] = {
                "exit_code": ec,
                "duration_ms": sr["duration_ms"],
                "input_sha": input_sha,
                "output_sha": commit,
                "commit_sha": commit,
                "stdout_sha256": digest,
                "cmd_fingerprint": sr["cmd_fingerprint"],
                "skipped_noop": bool(sr["skipped_noop"]),
                "ts": sr["ts"],
            }
        return stages

    @staticmethod
    def _validate_worktree_descriptors(row, modules_val, worktrees_val, integ_wt_val):
        if not isinstance(modules_val, list) or not modules_val or not all(isinstance(m, str) and m.strip() for m in modules_val):
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid modules_json")
        if not isinstance(worktrees_val, list) or not all(isinstance(w, dict) for w in worktrees_val):
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid worktrees_json")
        for w in worktrees_val:
            has_path = isinstance(w.get("path"), str) and bool(w["path"].strip())
            raw_b64 = w.get("path_b64")
            if raw_b64 is not None and (not isinstance(raw_b64, str) or not raw_b64.strip()):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid path_b64 type in worktrees_json")
            has_b64 = isinstance(raw_b64, str) and bool(raw_b64.strip())
            if not isinstance(w.get("module"), str) or not w["module"].strip() or not isinstance(w.get("branch"), str) or not w["branch"].strip() or not (has_path or has_b64):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: incomplete worktree descriptor in worktrees_json")
            if has_b64:
                try:
                    decode_os_str(raw_b64)
                except Exception as exc:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid path_b64 in worktrees_json") from exc
            raw_gd_b64 = w.get("git_dir_b64")
            if raw_gd_b64 is not None:
                if not isinstance(raw_gd_b64, str) or not raw_gd_b64.strip():
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid git_dir_b64 in worktrees_json")
                try:
                    decode_os_str(raw_gd_b64)
                except Exception as exc:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid git_dir_b64 in worktrees_json") from exc
        if integ_wt_val is not None:
            if not isinstance(integ_wt_val, dict):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid integration_worktree_json")
            has_ip = isinstance(integ_wt_val.get("path"), str) and bool(integ_wt_val["path"].strip())
            raw_ib = integ_wt_val.get("path_b64")
            if raw_ib is not None and (not isinstance(raw_ib, str) or not raw_ib.strip()):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid path_b64 type in integration_worktree_json")
            has_ib = isinstance(raw_ib, str) and bool(raw_ib.strip())
            if not (has_ip or has_ib):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: incomplete integration_worktree_json")
            if has_ib:
                try:
                    decode_os_str(raw_ib)
                except Exception as exc:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid path_b64 in integration_worktree_json") from exc
            raw_igd_b64 = integ_wt_val.get("git_dir_b64")
            if raw_igd_b64 is not None:
                if not isinstance(raw_igd_b64, str) or not raw_igd_b64.strip():
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid git_dir_b64 in integration_worktree_json")
                try:
                    decode_os_str(raw_igd_b64)
                except Exception as exc:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid git_dir_b64 in integration_worktree_json") from exc

    @staticmethod
    def _validate_run_policy(row, limits_val, policy_val):
        if not isinstance(limits_val, dict):
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: limits_json must be an object")
        if not isinstance(policy_val, dict):
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy_json must be an object")
        if "original_limits" in policy_val:
            orig_lim = policy_val["original_limits"]
            if not isinstance(orig_lim, dict):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy.original_limits must be an object, got {type(orig_lim).__name__}")
            for req_ok in ("max_wall_seconds", "step_timeout_seconds", "max_tokens", "max_cost_usd"):
                if req_ok not in orig_lim or orig_lim[req_ok] is None:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy.original_limits missing {req_ok}")
            orig_lim_err = validate_limits(
                orig_lim.get("max_wall_seconds"),
                orig_lim.get("step_timeout_seconds"),
                orig_lim.get("max_tokens"),
                orig_lim.get("max_cost_usd"),
                orig_lim.get("max_iterations", 0),
            )
            if orig_lim_err:
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy.original_limits invalid: {orig_lim_err}")
        for b64_k in ("repo_b64", "repo_common_dir_b64", "base_branch_b64", "resolved_target_ref_b64"):
            if b64_k in policy_val and policy_val[b64_k] is not None:
                b64_v = policy_val[b64_k]
                if not isinstance(b64_v, str) or not b64_v.strip():
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy.{b64_k} must be a non-empty string")
                try:
                    decode_os_str(b64_v)
                except Exception as exc:
                    raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid policy.{b64_k}") from exc
        for pstr_k in ("repo_common_dir", "resolved_target_ref", "design_md_blob_sha", "design_md_mode", "design_md_type"):
            if pstr_k in policy_val and policy_val[pstr_k] is not None and not isinstance(policy_val[pstr_k], str):
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: policy.{pstr_k} must be a string")

    def _hydrate_run_row(self, row: sqlite3.Row, stage_rows: list[sqlite3.Row]) -> dict[str, Any]:
        self._validate_run_columns(row)
        stages = self._hydrate_completed_stages(row, stage_rows)
        if "REVIEW" in stages and not stages["REVIEW"]["skipped_noop"]:
            detail = self.last_audit_detail(row["run_id"], "REVIEW", "STEP_END", head=stages["REVIEW"]["commit_sha"])
            if detail:
                stages["REVIEW"].update(_review_telemetry(detail))

        def _load_col_json(col: str, *, optional: bool = False) -> Any:
            raw_val = row[col]
            if raw_val is None or raw_val == "":
                if optional:
                    return None
                raise RuntimeError(f"corrupted ledger in run {row['run_id']}: missing {col}")
            try:
                return strict_json_loads(raw_val)
            except (ValueError, TypeError, RecursionError) as exc:
                raise RuntimeError(f"corrupted ledger JSON in run {row['run_id']} ({col}): {exc}") from None

        modules_val = _load_col_json("modules_json")
        worktrees_val = _load_col_json("worktrees_json")
        integ_wt_val = _load_col_json("integration_worktree_json", optional=True)
        cap_disc_val = _load_col_json("capability_discovery_json", optional=True)
        limits_val = _load_col_json("limits_json")
        policy_val = _load_col_json("policy_json")
        mc_val = _load_col_json("merge_conflicts_json", optional=True)
        rb_val = _load_col_json("rollback_json", optional=True)

        self._validate_worktree_descriptors(row, modules_val, worktrees_val, integ_wt_val)
        self._validate_run_policy(row, limits_val, policy_val)

        toks_used = row["tokens_used"]
        cost_used = row["cost_usd"]
        el_ms = row["elapsed_ms"]
        if isinstance(toks_used, bool) or not isinstance(toks_used, int) or toks_used < 0 or toks_used > SQLITE_MAX_INT:
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid tokens_used={toks_used!r}")
        if isinstance(cost_used, bool) or not isinstance(cost_used, (int, float)) or not math.isfinite(float(cost_used)) or float(cost_used) < 0:
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid cost_usd={cost_used!r}")
        if isinstance(el_ms, bool) or not isinstance(el_ms, int) or el_ms < 0 or el_ms > SQLITE_MAX_INT:
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid elapsed_ms={el_ms!r}")
        res_cnt = row["resumed_count"]
        if isinstance(res_cnt, bool) or not isinstance(res_cnt, int) or res_cnt < 0 or res_cnt > SQLITE_MAX_INT:
            raise RuntimeError(f"corrupted ledger in run {row['run_id']}: invalid resumed_count={res_cnt!r}")

        return {
            "schema_version": row["schema_version"],
            "run_id": row["run_id"],
            "db_path": str(self.db_path),
            "mode": row["mode"],
            "repo": row["repo"],
            "base_branch": row["base_branch"],
            "pre_merge_sha": row["pre_merge_sha"],
            "candidate_sha": row["candidate_sha"],
            "promoted_sha": row["promoted_sha"],
            "final_sha": row["final_sha"],
            "modules": modules_val,
            "query": row["query"],
            "status": row["status"],
            "current_stage": row["current_stage"],
            "completed_stages": stages,
            "worktrees": worktrees_val,
            "integration_worktree": integ_wt_val,
            "capability_discovery": cap_disc_val,
            "usage": {"tokens": toks_used, "cost_usd": float(cost_used)},
            "elapsed_ms": el_ms,
            "limits": limits_val,
            "policy": policy_val,
            "resumed_count": row["resumed_count"],
            "merge_conflicts": mc_val,
            "rollback": rb_val,
            "error": row["error"],
            "started_at": row["started_at"],
            "updated_at": row["updated_at"],
        }

    def has_audit_event(self, run_id: str, stage: str, event: str, head: str | None = None) -> bool:
        stage_safe = safe_utf8_text(stage)
        with self._lock:
            if head is not None:
                row = self.conn.execute(
                    "SELECT 1 FROM audit_events WHERE run_id = ? AND stage = ? AND event = ? AND head = ? LIMIT 1",
                    (run_id, stage_safe, event, head),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT 1 FROM audit_events WHERE run_id = ? AND stage = ? AND event = ? LIMIT 1",
                    (run_id, stage_safe, event),
                ).fetchone()
            return row is not None

    def last_audit_detail(self, run_id: str, stage: str, event: str, *, head: str | None = None) -> dict[str, Any] | None:
        stage_safe = safe_utf8_text(stage)
        with self._lock:
            if head is not None:
                row = self.conn.execute(
                    "SELECT detail_json FROM audit_events WHERE run_id = ? AND stage = ? AND event = ? AND head = ? ORDER BY id DESC LIMIT 1",
                    (run_id, stage_safe, event, head),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT detail_json FROM audit_events WHERE run_id = ? AND stage = ? AND event = ? ORDER BY id DESC LIMIT 1",
                    (run_id, stage_safe, event),
                ).fetchone()
            return json.loads(row["detail_json"]) if (row and row["detail_json"]) else None

    def has_active_promotion_ownership(self, run_id: str, head: str) -> bool:
        """Return True iff the latest RELEASE promotion event for this run actively owns `head` (not superseded by PROMOTE_FAILED or rollback)."""
        with self._lock:
            row = self.conn.execute(
                """
                SELECT event, head FROM audit_events
                WHERE run_id = ? AND stage = 'RELEASE'
                  AND event IN ('PROMOTE_INTENT', 'PROMOTED', 'PROMOTE_RECOVERED', 'PROMOTE_FAILED', 'ROLLBACK_INTENT', 'AUTO_ROLLBACK', 'ROLLBACK_OK', 'ROLLBACK_FAILED', 'TRIPPED_BUDGET', 'TRIPPED_TIMEOUT')
                ORDER BY id DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                return False
            return row["event"] in ("PROMOTE_INTENT", "PROMOTED", "PROMOTE_RECOVERED") and row["head"] == head

    def last_stage_head(self, run_id: str, stage: str) -> str | None:
        stage_safe = safe_utf8_text(stage)
        with self._lock:
            row = self.conn.execute(
                "SELECT head FROM audit_events WHERE run_id = ? AND stage = ? AND event IN ('STEP_END', 'STEP_FAILED', 'BUILD_COMMIT_RECORDED', 'INTEGRATE_STEP', 'INTEGRATE_OK') AND head IS NOT NULL ORDER BY id DESC LIMIT 1",
                (run_id, stage_safe),
            ).fetchone()
            return row["head"] if row else None

    def stage_recorded_heads(self, run_id: str, stage: str) -> set[str]:
        stage_safe = safe_utf8_text(stage)
        with self._lock:
            rows = self.conn.execute(
                "SELECT DISTINCT head FROM audit_events WHERE run_id = ? AND stage = ? AND event IN ('STEP_END', 'STEP_FAILED', 'BUILD_COMMIT_RECORDED', 'INTEGRATE_STEP', 'INTEGRATE_OK') AND head IS NOT NULL",
                (run_id, stage_safe),
            ).fetchall()
            return {str(r["head"]) for r in rows if r["head"]}

    def latest_release_event(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                """
                SELECT id, event, head, detail_json
                FROM audit_events
                WHERE run_id = ? AND stage = 'RELEASE'
                  AND event IN (
                      'PROMOTE_INTENT', 'PROMOTED', 'PROMOTE_FAILED',
                      'ROLLBACK_INTENT', 'AUTO_ROLLBACK', 'TRIPPED_TIMEOUT',
                      'TRIPPED_BUDGET', 'TRIPPED_MAX_ITERATIONS', 'DEPLOY_CHECK_MUTATED', 'ROLLBACK_FAILED',
                      'DEPLOY_CHECK_PASS'
                  )
                ORDER BY id DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row["id"],
                "event": row["event"],
                "head": row["head"],
                "detail": json.loads(row["detail_json"]) if row["detail_json"] else {},
            }

    def _format_audit_rows(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        return [
            {
                "id": r["id"],
                "ts": r["ts"],
                "stage": r["stage"],
                "event": r["event"],
                "exit_code": r["exit_code"],
                "timed_out": bool(r["timed_out"]),
                "duration_ms": r["duration_ms"],
                "tokens": r["tokens"],
                "cost_usd": r["cost_usd"],
                "head": r["head"],
                "detail": strict_json_loads(r["detail_json"]) if r["detail_json"] else None,
            }
            for r in rows
        ]

    def list_audit_events(self, run_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM (SELECT * FROM audit_events WHERE run_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (run_id, limit),
            ).fetchall()
        return self._format_audit_rows(rows)

    def inspect_run(self, run_id: str | None = None, limit: int = 100) -> dict[str, Any] | None:
        """Read run metadata, checkpoints, and most recent audit events from a single consistent SQLite snapshot."""
        if run_id and run_id != "latest":
            try:
                run_id.encode("utf-8")
            except UnicodeEncodeError:
                return None
        with self._read_snapshot():
            table = self._validate_schema_unlocked()
            if not run_id or run_id == "latest":
                row = self.conn.execute("SELECT * FROM runs ORDER BY updated_at DESC LIMIT 1").fetchone()
            else:
                row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            rid = row["run_id"]
            audit_status = "not_verified"
            if self.hmac_key is not None or self.audit_anchor_file is not None:
                if not self.verify_audit_chain(rid):
                    raise LedgerTamperError(f"audit verification failed for run {rid!r} (chain or anchor mismatch)")
                audit_status = "verified"
            total_row = self.conn.execute("SELECT COUNT(*) AS cnt FROM audit_events WHERE run_id = ?", (rid,)).fetchone()
            total_events = int(total_row["cnt"]) if total_row else 0
            ev_rows = self.conn.execute(
                "SELECT * FROM (SELECT * FROM audit_events WHERE run_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (rid, limit),
            ).fetchall()
            stage_rows = self.conn.execute(
                f"SELECT * FROM {table} WHERE run_id = ?", (rid,)
            ).fetchall()
        run_obj = self._hydrate_run_row(row, stage_rows)
        events = self._format_audit_rows(ev_rows)
        return {
            "run": run_obj,
            "audit_status": audit_status,
            "checkpoints": [
                {"stage": r["stage"], **run_obj["completed_stages"].get(r["stage"], dict(r))}
                for r in sorted(stage_rows, key=lambda row: row["ts"])
            ],
            "audit_events": events,
            "audit_events_total": total_events,
            "audit_events_truncated": total_events > len(events),
        }
