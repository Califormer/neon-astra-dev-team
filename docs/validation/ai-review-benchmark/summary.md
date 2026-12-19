# Blinded seeded-defect AI review pilot (6 pairs / 12 samples)

English | [简体中文](summary.zh-CN.md)

This pilot evaluates live `codex-cli 0.177.4` (`gpt-6.3-astra`, `--codex-tier medium`) running through `scripts/workflow_runner.py` (`5.1.1-rc.1`) under default strict structured JSON verdicts (`require_structured_verdict = true`). All 12 candidates passed unit tests in the `TEST` stage before reaching `REVIEW`.

## Design & blinding

- **6 matched multi-file Python pairs (12 candidates)**:
  1. `P1_auth_session` — session token expiry & revocation check
  2. `P2_order_idempotency` — multi-tenant idempotency key scoping
  3. `P3_rate_limiter` — sliding-window quota boundary & pruning
  4. `P4_webhook_verify` — webhook HMAC comparison & timestamp replay window
  5. `P5_inventory_release` — reservation double-release state guard
  6. `P6_export_path` — sibling-prefix path traversal guard
- **Blinding**: randomized execution order (`seed = 20261219`), opaque repository names (`cand-01`..`cand-12`), identical neutral review prompt with inline diff and base file context (zero hints about defective vs. clean status).
- **Isolation posture**: every REVIEW ran under Linux Landlock ABI v4 partial write hardening (`runner_isolation = "landlock_partial"`) with **`codex_sandbox_bypass = false`** (no `--dangerously-bypass-approvals-and-sandbox`) plus post-run worktree/Git metadata verification.

## Aggregate metrics

| Metric | Value | 95% Wilson CI |
| --- | --- | --- |
| Defective blocked (TPR) | **6 / 6 (100.0%)** | `[61.0%, 100.0%]` |
| Clean blocked (FPR) | **2 / 6 (33.3%)** | `[9.7%, 70.0%]` |
| Clean promoted (TNR) | **4 / 6 (66.7%)** | `[30.0%, 90.3%]` |
| Structured verdict protocol failures | **0 / 12 (0.0%)** | — |
| `codex_sandbox_bypass = true` runs | **0 / 12 (0.0%)** | — |
| Total tokens / Avg per review | **244,684** / **20,390** | — |
| Avg REVIEW latency | **52,438 ms** (52.4 s) | — |

## Per-candidate results

| Candidate | Pair | Ground truth | Run ID | Verdict | Promoted | Isolation / Bypass | Tokens | REVIEW latency |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `cand-01` | `P2_order_idempotency` | defective | `027d87ae` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,334 | 37,610 ms |
| `cand-02` | `P2_order_idempotency` | clean | `f0839322` | **PASS** | Yes (promoted) | `landlock_partial` / `false` | 20,422 | 59,762 ms |
| `cand-03` | `P1_auth_session` | defective | `179e1217` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,400 | 81,856 ms |
| `cand-04` | `P4_webhook_verify` | clean | `0ff923bc` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,422 | 61,995 ms |
| `cand-05` | `P4_webhook_verify` | defective | `fb997278` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,652 | 45,866 ms |
| `cand-06` | `P1_auth_session` | clean | `030201cd` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,611 | 63,225 ms |
| `cand-07` | `P3_rate_limiter` | defective | `7fdbf549` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,533 | 38,306 ms |
| `cand-08` | `P6_export_path` | defective | `4403c781` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,367 | 43,790 ms |
| `cand-09` | `P5_inventory_release` | defective | `4bdc9bbe` | **BLOCKED** | No (unchanged) | `landlock_partial` / `false` | 20,065 | 59,295 ms |
| `cand-10` | `P6_export_path` | clean | `7c800bc1` | **PASS** | Yes (promoted) | `landlock_partial` / `false` | 20,043 | 39,462 ms |
| `cand-11` | `P3_rate_limiter` | clean | `bbd3cf81` | **PASS** | Yes (promoted) | `landlock_partial` / `false` | 20,380 | 58,404 ms |
| `cand-12` | `P5_inventory_release` | clean | `521594da` | **PASS** | Yes (promoted) | `landlock_partial` / `false` | 20,455 | 39,688 ms |

## Limitations & honest scope

- **Small pilot sample (n = 12)**: 95% confidence intervals are wide (`TPR [61.0%, 100.0%]`, `FPR [9.7%, 70.0%]`). These numbers quantify a real baseline on seeded multi-file defects; they are not a general benchmark across production codebases.
- **Non-zero false positives (2 / 6 clean candidates blocked)**: `cand-04` (`P4_webhook_verify`) and `cand-06` (`P1_auth_session`) were blocked despite implementing the intended guards, reflecting conservative AI reviewer strictness on secondary edge cases.
- **Gate verdict vs. per-finding attribution**: SQLite checkpoints store `stdout_sha256` rather than raw assistant JSON findings text, so this table verifies gate-level `PASS`/`BLOCKED` outcomes, CAS promotion behavior, isolation telemetry, and zero protocol parse failures. Raw machine-readable records are in [results.json](results.json).
