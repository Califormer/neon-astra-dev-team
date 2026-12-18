"""SQLite schema and v3/v4 migrations."""
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    mode TEXT NOT NULL,
    repo TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    pre_merge_sha TEXT NOT NULL,
    candidate_sha TEXT,
    promoted_sha TEXT,
    final_sha TEXT,
    modules_json TEXT NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL,
    current_stage TEXT NOT NULL,
    worktrees_json TEXT NOT NULL,
    integration_worktree_json TEXT,
    capability_discovery_json TEXT,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    limits_json TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    resumed_count INTEGER NOT NULL DEFAULT 0,
    merge_conflicts_json TEXT,
    rollback_json TEXT,
    error TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    audit_count INTEGER NOT NULL DEFAULT 0,
    audit_head TEXT NOT NULL DEFAULT '',
    audit_chain_alg TEXT NOT NULL DEFAULT 'sha256'
);
CREATE TABLE IF NOT EXISTS control_decisions (
    cache_key TEXT PRIMARY KEY, run_id TEXT, gate TEXT, layer TEXT, action TEXT,
    payload_json TEXT, created_at REAL, expires_at REAL, hit_count INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS step_checkpoints (
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    exit_code INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    input_sha TEXT,
    output_sha TEXT,
    commit_sha TEXT,
    stdout_sha256 TEXT,
    cmd_fingerprint TEXT,
    skipped_noop INTEGER NOT NULL DEFAULT 0,
    ts TEXT NOT NULL,
    PRIMARY KEY (run_id, stage),
    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    stage TEXT NOT NULL,
    event TEXT NOT NULL,
    exit_code INTEGER,
    timed_out INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    head TEXT,
    detail_json TEXT,
    prev_hash TEXT NOT NULL DEFAULT '',
    event_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_run_id ON audit_events(run_id, id);
CREATE TABLE IF NOT EXISTS file_claims (
    run_id TEXT NOT NULL,
    module TEXT NOT NULL,
    path TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, path)
);
CREATE TABLE IF NOT EXISTS interface_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    module TEXT NOT NULL,
    topic TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notices_run_id ON interface_notices(run_id, id);
"""


class SchemaMixin:
    _REQUIRED_SCHEMA_COLS: dict[str, frozenset[str]] = {
        "runs": frozenset({
            "run_id", "schema_version", "mode", "repo", "base_branch", "pre_merge_sha",
            "candidate_sha", "promoted_sha", "final_sha", "modules_json", "query", "status",
            "current_stage", "worktrees_json", "integration_worktree_json",
            "capability_discovery_json", "tokens_used", "cost_usd", "elapsed_ms",
            "limits_json", "policy_json", "resumed_count", "merge_conflicts_json",
            "rollback_json", "error", "started_at", "updated_at",
        }),
        "step_checkpoints": frozenset({
            "run_id", "stage", "exit_code", "duration_ms", "input_sha",
            "output_sha", "cmd_fingerprint", "skipped_noop", "ts",
        }),
        "audit_events": frozenset({
            "id", "run_id", "ts", "stage", "event", "exit_code", "timed_out",
            "duration_ms", "tokens", "cost_usd", "head", "detail_json",
        }),
    }

    def _migrate_schema(self) -> None:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            table = self._validate_schema_unlocked()
            if table == "completed_stages":
                self.conn.execute("ALTER TABLE completed_stages RENAME TO step_checkpoints")
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(step_checkpoints)")}
            for name in ("commit_sha", "stdout_sha256"):
                if name not in columns:
                    self.conn.execute(f"ALTER TABLE step_checkpoints ADD COLUMN {name} TEXT")

            audit_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(audit_events)")}
            run_cols = {r[1] for r in self.conn.execute("PRAGMA table_info(runs)")}
            if "audit_chain_alg" not in run_cols:
                self.conn.execute("ALTER TABLE runs ADD COLUMN audit_chain_alg TEXT NOT NULL DEFAULT 'sha256'")
            chain = (audit_cols & {"prev_hash", "event_hash"}) | (run_cols & {"audit_head", "audit_count"})
            if not chain:
                self.conn.execute("ALTER TABLE runs ADD COLUMN audit_head TEXT NOT NULL DEFAULT ''")
                self.conn.execute("ALTER TABLE runs ADD COLUMN audit_count INTEGER NOT NULL DEFAULT 0")
                for name in ("prev_hash", "event_hash"):
                    self.conn.execute(f"ALTER TABLE audit_events ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
                for (rid,) in self.conn.execute("SELECT run_id FROM runs").fetchall():
                    previous = ""
                    for row in self._audit_rows(rid).fetchall():
                        previous = self._link_event(row, previous)
            elif len(chain) != 4:
                raise RuntimeError("corrupted ledger schema: incomplete audit chain")

    def _validate_schema_unlocked(self) -> str:
        # Read-only inspection must also work on an untouched v3 ledger.
        table = "step_checkpoints"
        if not self.conn.execute("PRAGMA table_info(step_checkpoints)").fetchone():
            table = "completed_stages"
        for tbl, req_cols in self._REQUIRED_SCHEMA_COLS.items():
            if tbl == "step_checkpoints":
                tbl = table
            cols = {str(r[1]) for r in self.conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            missing = sorted(req_cols - cols)
            if missing:
                raise RuntimeError(f"corrupted ledger schema: table {tbl!r} missing required columns: {', '.join(missing)}")
        return table
