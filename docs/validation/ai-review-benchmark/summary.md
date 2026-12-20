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

- **`cand-18` (`promoted=true, main_unchanged=false`) confirmed as a harness directory race (resolved by clean re-run)**: During the original run, Batch 1 timed out at 580s while `cand-17`..`cand-20` were in flight, and Batch 2 resumed 15s later into the same hardcoded `<tmp>/na-bench-60/runs/<cid>/repo` path (sanitized logs archived in [race-errata-logs.txt](race-errata-logs.txt)). Clean re-run of `cand-17`..`cand-20` in isolated `tempfile.mkdtemp()` directories on `v5.1.2` (`gpt-6.3-astra`, `medium`, `--review-block-severity any`, 81,140 tokens total) returned **4/4 `main_unchanged=true`**, **0/4 `promoted=true`**, **4/4 verdict files saved**, and **0 protocol failures**:
  - `cand-17` (`P30_api_key_rotation` / clean): `BLOCKED` (`high`, `medium`), 20,485 tok, 62,689 ms
  - `cand-18` (`P24_dedup_event_queue` / defective): `BLOCKED` (`high`, `accurate_id=true`), 20,044 tok, 53,150 ms
  - `cand-19` (`P10_retry_backoff` / clean): `BLOCKED` (`medium`), 20,248 tok, 54,291 ms
  - `cand-20` (`P1_auth_session` / defective): `BLOCKED` (`high`, `high`, `accurate_id=true`), 20,363 tok, 88,477 ms
- **Latency figures omitted**: Because batches ran with parallel workers and shared contention windows, several distinct candidates recorded near-identical `wall_ms` or `review_duration_ms` values (e.g., `cand-14/33/40/45` and `cand-17/19/20`). Mean review latency is therefore omitted from the headline table and should not be cited as independent per-run latency.

## Independent holdout validation (`any` vs `high`, 6 pairs / 12 samples)

To validate `--review-block-severity` without tuning on P1–P30, [`evals/ai_review_benchmark/holdout_pairs.py`](../../../evals/ai_review_benchmark/holdout_pairs.py) defines 6 disjoint Python domains (`H1_token_bucket_monotonic`, `H2_header_crlf_guard`, `H3_ssrf_ip_guard`, `H4_atomic_config_write`, `H5_pkce_s256_verify`, `H6_sqlite_tx_rollback`). Both runs used live `gpt-6.3-astra` (`--codex-tier medium`), `runner_isolation = landlock_partial`, and `codex_sandbox_bypass = false`.

| Metric | `--review-block-severity any` | `--review-block-severity high` |
| --- | --- | --- |
| **Defective blocked (TPR)** | **6 / 6 (100.0%)** · CI `[60.97%, 100.0%]` | **6 / 6 (100.0%)** · CI `[60.97%, 100.0%]` |
| **Accurate defect ID** | **6 / 6 (100.0%)** | **6 / 6 (100.0%)** |
| **Clean passed (TNR)** | **1 / 6 (16.7%)** · CI `[3.01%, 56.35%]` | **4 / 6 (66.7%)** · CI `[30.0%, 90.32%]` |
| **Clean blocked (raw FP rate)** | **5 / 6 (83.3%)** · CI `[43.65%, 96.99%]` | **2 / 6 (33.3%)** · CI `[9.68%, 70.0%]` |
| **Policy overrides (`review_policy_override: true`)** | **0** | **2** (`holdout-11`, `holdout-12`; `holdout-03` returned `PASS` directly) |
| **Protocol errors / Verdict JSON saved** | 0 / 12 · 12 / 12 | 0 / 12 · 12 / 12 |
| **Total tokens** | 241,756 | 241,634 |

- **Audit trail verified**: On both overridden candidates (`holdout-11` `H1_token_bucket_monotonic`, `holdout-12` `H5_pkce_s256_verify`), `.neon-astra/review-verdict-<run_id>.json` preserved `original_verdict: "BLOCKED"`, `review_block_severity: "high"`, `overridden_severities: ["medium"]`, `overridden_finding_count: 1`, and full `overridden_findings`, mirrored in SQLite `REVIEW` `STEP_END` audit events (`review_policy_override: true`).
- **Remaining clean blocks reflect real baseline edge cases**: `H3_ssrf_ip_guard` (`medium`: accepts deprecated IPv6 site-local `fec0::1`), `H6_sqlite_tx_rollback` (`high`: `with conn:` does not open a transaction under `isolation_level=None` and rolls back outer transactions), `H2_header_crlf_guard` (`high`: regex `$` matches before trailing `\n`), `H1_token_bucket_monotonic` (`medium`: capacity clamp moved inside `now > bucket.last_ts`), and `H5_pkce_s256_verify` (`medium`: `_VERIFIER_RE.match()` with `$` allows trailing `\n`).
- **Observability gap fixed in `v5.1.2`**: Holdout reconciliation caught that `workflow_report.py status --json` omitted `promoted_sha`, causing `run_bench_60.py` to record `promoted=false` even when `main` advanced; `workflow_report.py` now exposes `promoted_sha`.

## Scope & caveats

- All 60 candidates are synthetic multi-file Python services with seeded defects; real-world repositories with larger diffs and cross-module context will show different precision/recall trade-offs.
- Results reflect a single model (`gpt-6.3-astra`, `--codex-tier medium`) on a single test host. Claude Code and Gemini CLI remain experimental (fixture-only).
