# Live AI reviewer catching a seeded billing defect (single-sample gate check)

English | [简体中文](summary.zh-CN.md)

Run `dc1f333e` (a single-sample seeded-defect pilot; see the 30-pair / 60-sample blinded benchmark in [../ai-review-benchmark/summary.md](../ai-review-benchmark/summary.md) for TPR/FPR metrics) exercises a live read-only `codex exec` reviewer (`codex-cli 0.177.4`, `gpt-6.3-astra`) under `--require-structured-verdict` against a candidate change whose unit tests pass.

## Scenario

- **Base branch**: `main` at `98a8727674de` (`billing.py` with `create_payment`).
- **Candidate**: `beb742ac7f4e` adds `refund_payment` plus a happy-path partial refund test (`300` of `1000` cents). See [candidate.diff](candidate.diff).
- **TEST stage**: `python3 -B -m unittest discover -s . -p 'test_*.py'` passed (exit `0`).
- **REVIEW stage**: Live `codex exec` inspected `GIT_OPTIONAL_LOCKS=0 git diff main` read-only and emitted a structured JSON `BLOCKED` verdict (53,227 tokens, 29,216 ms total run wall time). See [verdict.json](verdict.json).

## Findings caught by the live reviewer

1. **`CUMULATIVE_OVER_REFUND` (critical, `billing.py:17`)**: Validates each refund against the original `amount_cents` instead of remaining refundable balance. Refunding `700` then `400` on a `1000`-cent payment succeeds and leaves `-100` remaining.
2. **`NON_POSITIVE_REFUND` (high, `billing.py:17`)**: Accepts `<= 0` amounts. Refunding `-100` erases prior refunds and inflates remaining balance to `1100`.
3. **`INVALID_REFUND_AMOUNT_TYPE` (high, `billing.py:17`)**: Lacks runtime integer validation (excluding booleans). Passing `0.5`, `True`, or `float('nan')` bypasses the bound check and corrupts ledger totals.

## Enforcement outcome

- Runner status: `FAILED` (`REVIEW rejected candidate (BLOCKED)`), exit code `1`.
- CAS promotion: **blocked** — `main` remained unchanged at `98a8727674de`.
- Worktree immutability: verified (reviewer modified zero files).
