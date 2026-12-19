# Stable validation

English | [简体中文](README.zh-CN.md)

Run `python3 tests/validate_phase4.py` from the checkout with Git, Python, Node and Go available. Each case starts in a fresh, clean Git repository with an external SQLite ledger. The success cases use a shell builder and a deterministic reviewer that checks the verification receipt exists and runs Git diff checks. The Node case uses JavaScript in the requested repo-typescript directory.

The generator checks candidate contents, target SHAs and audit chains before writing allowlisted stage names, outcomes, durations and commit IDs. Durations are measured in milliseconds. Null marks an event without a measured interval. No runner transcript or database is exported.

- [Environment](environment.md) and [compatibility](compatibility-matrix.md)
- [Python](repo-python/summary.md), [Node](repo-typescript/summary.md), [Go](repo-compiled/summary.md)
- [Admission and failure cases](rollback/admission.md), [deployment failure](rollback/deploy-failure.md), [interrupted recovery](rollback/interrupted-recovery.md), [concurrent change](rollback/concurrent-ref-change.md)

The interruption fixture exits the runner after durable compensation intent and before the rollback CAS. The concurrent case commits independently before resume. The missing-backend cases simulate initial Bubblewrap availability with a local backend. Resume uses the actual unavailable host capability. No isolated run is claimed.
