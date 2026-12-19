# Validation evidence

English | [简体中文](README.zh-CN.md)

Run `python3 tests/validate_phase4.py` from the checkout with Git, Python, Node and Go available to regenerate the deterministic shell baseline. Live Codex multi-repo and AI bug-catch records are archived separately below.

- [Environment](environment.md) and [compatibility matrix](compatibility-matrix.md)
- **Live Codex (`gpt-6.3-astra`)**: [Python / Node.js / Go multi-repo runs](codex-live-multi-repo/summary.md) and [live AI reviewer catching a real billing bug](ai-review-real-bug/summary.md)
- **Deterministic shell baseline**: [Python](repo-python/summary.md), [Node](repo-typescript/summary.md), [Go](repo-compiled/summary.md)
- **Failure & rollback drills**: [Admission and failure cases](rollback/admission.md), [deployment failure](rollback/deploy-failure.md), [interrupted recovery](rollback/interrupted-recovery.md), [concurrent change](rollback/concurrent-ref-change.md)

The interruption fixture exits the runner after durable compensation intent and before the rollback CAS. The concurrent case commits independently before resume. The missing-backend cases simulate initial Bubblewrap availability with a local backend. Resume uses the actual unavailable host capability. No isolated run is claimed.
