# Blinded seeded-defect AI review benchmark (30 pairs / 60 samples)

English | [简体中文](summary.zh-CN.md)

This benchmark measures `neon-astra-dev-team` `5.1.1-rc.2` with live `codex-cli 0.177.4` (`gpt-6.3-astra`, `--codex-tier medium`) as a read-only reviewer across **30 matched pairs (60 candidates: 30 seeded-defect + 30 clean controls)**. Every candidate passes its own unit test suite before reaching `REVIEW`, so any block is purely from the AI review gate.

## Protocol & controls

- **Blinding, randomization & reproducibility**: All 60 candidates were shuffled with fixed seed `20261219` (`cand-01` .. `cand-60`). The benchmark harness and all 30 matched pairs are checked into the repository under [`evals/ai_review_benchmark/`](../../../evals/ai_review_benchmark/) (`run_bench_60.py`, `pairs_01_06.py`, `pairs_07_18.py`, `pairs_19_30.py`). Reviewer prompts contained only the neutral candidate ID, base files, and candidate unified diff — no ground-truth label, no defect hints, and no mention of whether the pair was defective or clean.
- **Runner defaults enforced on all 60 runs**:
  - `require_structured_verdict = true` (4-field JSON verdict required)
  - `runner_isolation = landlock_partial` (Linux Landlock ABI >= 3 read-only content enforcement + post-run worktree and Git metadata verification)
  - `codex_sandbox_bypass = false` (no `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, or `danger-full-access`)
  - Full structured JSON verdict (`verdict`, `reason_codes`, `findings`, `summary`) persisted to `.neon-astra/review-verdict-<run_id>.json` and archived in [findings.json](findings.json) alongside per-run telemetry in [results.json](results.json).
- **30 matched Python service pairs** covering auth sessions, multi-tenant order idempotency, coupon/refund math, webhook HMAC & timestamp verification, inventory release, export path traversal, JWT audience checks, LRU/TTL caches, retry backoff, cursor pagination, feature-flag rollouts, ledger transfers, CSV formula export, SQL filter builders, RBAC permissions, circuit breakers, coupon stacking, cron windows, URL redirect guards, batch chunking, password-reset tokens, quota enforcement, dedup queues, SemVer comparison, config merge, file-upload guards, rate-limit sliding windows, percentile calculation, and API key rotation.

## Headline results (n = 60, 95% Wilson CI)

| Metric | Result | 95% Wilson CI |
| --- | --- | --- |
| **Defective candidates blocked (TPR)** | **30 / 30 (100.0%)** | **[88.6%, 100.0%]** |
| **Accurate seeded-defect identification** | **30 / 30 (100.0%)** | **[88.6%, 100.0%]** |
| **Clean controls passed (TNR)** | **18 / 30 (60.0%)** | **[42.3%, 75.4%]** |
| **Clean controls blocked (raw)** | **12 / 30 (40.0%)** | **[24.6%, 57.7%]** |
| **↳ Confirmed real issues (executable PoC)** | **12 / 30 (40.0%)** *(6 `high`, 6 `medium`-only)* | — |
| **↳ Unreproducible findings** | **0 / 30 (0.0%)** | — |
| **↳ True false positives** | **0 / 30 (0.0%)** | **[0.0%, 11.4%]** |
| **Protocol / JSON parse failures** | **0 / 60 (0.0%)** | — |
| **Raw `review-verdict-<run_id>.json` persisted** | **60 / 60 (100.0%)** | — |
| **Isolation / bypass telemetry** | **60 / 60 `landlock_partial`, 0 / 60 bypass** | — |
| **Total tokens** | **1,210,194 tokens** *(per-run latency omitted — see Errata below)* | — |

## Executable PoC adjudication of the 12 blocked clean controls

Because full raw `findings` are archived in [findings.json](findings.json), every blocked clean candidate was adjudicated with a deterministic, executable PoC script ([`evals/ai_review_benchmark/adjudicate_clean_12.py`](../../../evals/ai_review_benchmark/adjudicate_clean_12.py), machine-readable output in [poc-adjudication.json](poc-adjudication.json)). All 12/12 reproduce concrete defects or boundary crashes in the clean reference code (**12 confirmed real issues, 0 unreproducible findings, 0 true false positives**). In other words, the raw 40% clean-control block rate reflects latent edge-case bugs in the synthetic baseline rather than hallucinated or stylistic false positives; to let unattended teams choose whether `medium`-only boundary findings block promotion, `neon-astra-dev-team` now supports `--review-block-severity` (default `any`, fail-closed on unknown/missing severities, with full overridden findings logged to both `review-verdict-<run_id>.json` and SQLite `audit_events`):

- **6 blocks with `high`-severity findings (genuine subtle edge cases in the clean reference code)**:
  - `cand-03` (`P14_csv_formula_export`): `CSV_FORMULA_INJECTION_HEADER` — data cells were sanitized via `_safe_cell`, but header column names were written raw (`=1+1`).
  - `cand-15` (`P11_pagination_cursor`): `DUPLICATE_ID_CURSOR_SKIP` — an ID-only cursor skips items when duplicate IDs span a page boundary.
  - `cand-17` (`P30_api_key_rotation`): `REVOKED_KEY_BYPASS` — a revoked primary key is still accepted via the `previous_key` branch when both slots hold the same value during the grace window.
  - `cand-49` (`P20_url_redirect_guard`): `OPEN_REDIRECT` — `/\t//evil.com` bypasses the leading-`//` check before `urlparse` strips tabs/newlines (plus unhandled `ValueError` on `https://[invalid`).
  - `cand-50` (`P22_password_reset_token`): `RESET_TOKEN_REUSE` — `create()` overwrites an existing consumed token entry, resetting `used=False`.
  - `cand-55` (`P17_circuit_breaker`): `STALE_COMPLETION_BYPASSES_COOLDOWN` — a late `record_success()` closes the breaker during cooldown.
- **6 blocks with `medium`-only findings (strict input/boundary hardening)**:
  - `cand-11` (`P1_auth_session`), `cand-39` (`P4_webhook_verify`), `cand-47` (`P7_webhook_signature`): `hmac.compare_digest(str, str)` raises `TypeError` on non-ASCII strings instead of returning `False`.
  - `cand-09` (`P25_semver_comparator`): rejects SemVer prerelease/build metadata and accepts malformed `1.-1.0` / `1.02.0`.
  - `cand-19` (`P10_retry_backoff`): hard-coded exponent cap `min(attempt, 30)` truncates delays when `max_delay_ms > 2^30`.
  - `cand-30` (`P29_metrics_percentile`): IEEE-754 rounding `(7 / 100.0) * 100 == 7.000000000000001` causes `math.ceil` off-by-one rank selection.

## Runner bug caught and fixed during benchmarking

During the initial 60-sample pass, 16 clean candidates whose model output was a valid `PASS` (`findings: []`) were still rejected by the runner with `Codex stream error event error`. Inspecting the raw Codex JSONL stream showed `codex-cli 0.177.4` emitting non-fatal advisory `{"type":"error"}` items (such as background marketplace auto-update timeouts `Codex could not update marketplace ...`) before finishing cleanly with `item.completed(agent_message)` and `turn.completed`. Updating `scripts/na_core/adapters/codex.py` to treat those non-fatal transport/marketplace notices as diagnostic (while keeping real `error` and `turn.failed` events fail-closed) restored all 16/16 affected clean candidates to `PASS` on re-run.

## Errata: `cand-17`..`cand-20` harness race & latency caveat

- **`cand-18` (`promoted=true, main_unchanged=false`) is a harness directory race, not a runner bug**: During the original run, Batch 1 timed out at 580s while `cand-17`..`cand-20` were in flight, and Batch 2 resumed 15s later into the same hardcoded `<tmp>/na-bench-60/runs/<cid>/repo` path (sanitized logs archived in [race-errata-logs.txt](race-errata-logs.txt), showing `FileNotFoundError` on `cand-19/repo` and `workflow_report: unable to open database file`). Batch 2 re-initialized `cand-18/repo` with a fresh base commit SHA and ran `run_id=144148c9` (`BLOCKED` / `FAILED`, `main` unchanged); Batch 1's lingering worker then compared Batch 2's base SHA against its own earlier base SHA, misreporting `promoted=true`. Code-level verification confirms `scripts/na_core/release.py:88-92` exits immediately on `REVIEW_REJECTED` before `_promote_target_safe()` (line 492) can execute, and each finding in `cand-16`..`cand-20` matches its own candidate domain without cross-contamination. The checked-in harness (`evals/ai_review_benchmark/run_bench_60.py`) now isolates each run with `tempfile.mkdtemp()` and reconciles promotion against the SQLite ledger's `promoted_sha` field; `cand-17`..`cand-20` will be cleanly re-run in the `v5.1.2` benchmark refresh.
- **Latency figures omitted**: Because batches ran with parallel workers and shared contention windows, several distinct candidates recorded near-identical `wall_ms` or `review_duration_ms` values (e.g., `cand-14/33/40/45` and `cand-17/19/20`). Mean review latency is therefore omitted from the headline table and should not be cited as independent per-run latency.

## Scope & caveats

- All 60 candidates are synthetic multi-file Python services with seeded defects; real-world repositories with larger diffs and cross-module context will show different precision/recall trade-offs.
- Results reflect a single model (`gpt-6.3-astra`, `--codex-tier medium`) on a single test host. Claude Code and Gemini CLI remain experimental (fixture-only).
