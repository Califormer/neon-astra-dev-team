-- SQLite export from 7b729e8. Bind REPO and HEAD in runs to the test Git checkout.
BEGIN TRANSACTION;
CREATE TABLE audit_events (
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
INSERT INTO "audit_events" VALUES(1,'45abcdef','2026-12-18T09:15:18.334351+00:00','INIT','STARTED',NULL,0,NULL,0,0.0,NULL,NULL,'','a5a8c0c7ba9f24dd7afa7e4db659787eefd308dd1ad3fea1f2e3911a917edf8e');
CREATE TABLE control_decisions (
    cache_key TEXT PRIMARY KEY, run_id TEXT, gate TEXT, layer TEXT, action TEXT,
    payload_json TEXT, created_at REAL, expires_at REAL, hit_count INTEGER DEFAULT 0
);
CREATE TABLE file_claims (
    run_id TEXT NOT NULL,
    module TEXT NOT NULL,
    path TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    PRIMARY KEY (run_id, path)
);
CREATE TABLE interface_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    module TEXT NOT NULL,
    topic TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE runs (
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
INSERT INTO "runs" VALUES('45abcdef','4.5','standard','REPO','main','HEAD',NULL,NULL,NULL,'["default"]','','RUNNING','INIT','[]',NULL,NULL,0,0.0,0,'{"max_wall_seconds": 1800.0, "step_timeout_seconds": 300.0, "max_tokens": 500000, "max_iterations": 0, "max_cost_usd": 5.0}','{"original_limits": {"max_wall_seconds": 1800.0, "step_timeout_seconds": 300.0, "max_tokens": 500000, "max_iterations": 0, "max_cost_usd": 5.0}, "allow_noop_stages": false, "require_review": true, "base_branch_b64": "bWFpbg==", "resolved_target_ref": "refs/heads/main", "resolved_target_ref_b64": "cmVmcy9oZWFkcy9tYWlu", "token_overflow": false, "cost_usd_exact": "0", "required_gates": {"design": false, "review": true, "deploy_check": false}}',0,NULL,NULL,NULL,'2026-12-18T09:15:18.315557+00:00','2026-12-18T09:15:18.333992+00:00',1,'a5a8c0c7ba9f24dd7afa7e4db659787eefd308dd1ad3fea1f2e3911a917edf8e','sha256');
CREATE TABLE step_checkpoints (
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
CREATE INDEX idx_audit_run_id ON audit_events(run_id, id);
CREATE INDEX idx_notices_run_id ON interface_notices(run_id, id);
DELETE FROM "sqlite_sequence";
INSERT INTO "sqlite_sequence" VALUES('audit_events',1);
COMMIT;
