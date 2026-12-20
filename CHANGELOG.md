# Changelog

English | [简体中文](CHANGELOG.zh-CN.md)

## 5.1.2 Stable · 2026-12-20

- **Executable PoC adjudication of the 12 blocked clean controls**: `evals/ai_review_benchmark/adjudicate_clean_12.py` archived deterministic PoC results in `docs/validation/ai-review-benchmark/poc-adjudication.json`: **12/30 confirmed real issues** (6 `high`, 6 `medium`-only), **0/30 unreproducible findings**, **0/30 true false positives (95% Wilson CI [0.0%, 11.4%])**.
- **Added `--review-block-severity {any,low,medium,high}` policy & audit trail**: Defaults to `any` (fail-closed on unknown/missing severities, empty `findings`, or `REJECTED`/`FAIL`). When a lower-severity `BLOCKED` verdict is overridden to `PASS`, the original verdict and full overridden findings are preserved in `.neon-astra/review-verdict-<run_id>.json` (`policy_override`) and SQLite `REVIEW` `STEP_END` audit events (`review_policy_override: true`). Locked against drift on resume.
- **Clean re-run of `cand-17`..`cand-20` (race errata resolved)**: Re-running with isolated `tempfile.mkdtemp()` directories yielded **4/4 `main_unchanged=true`**, **0/4 `promoted=true`**, **4/4 verdict files saved**, and **0 protocol failures**, confirming the prior `cand-18` `promoted=true` record was strictly a harness directory race.
- **Independent Holdout validation (6 pairs / 12 samples, `any` vs `high`)**: Added `evals/ai_review_benchmark/holdout_pairs.py` (domains disjoint from P1–P30). Live `gpt-6.3-astra` (`medium`) comparison: `any` blocked **6/6 defective (TPR 100.0%, 95% CI [60.97%, 100.0%])** and **5/6 clean** (1/6 passed, 0 overrides); `high` preserved **6/6 defective (TPR 100.0%)** while lifting clean pass rate to **4/6 (TNR 66.7%, 95% CI [30.0%, 90.32%])** with **2 verified `review_policy_override: true` overrides** (`holdout-11`, `holdout-12`; 0 protocol failures).
- **Exposed `promoted_sha` in `workflow_report.py status --json`**: Closes the observability gap caught during holdout reconciliation so benchmark scripts can read the ledger's promotion commit directly.

## 5.1.1 Stable · 2026-12-19

- **Fixed PyPI wheel layout bug in `complexity.py`**: Caught during clean-room second-host verification — `neon-astra-gate --self-test` now resolves both source-checkout `scripts/` and wheel-installed `neon_astra/_scripts/` layouts and normalizes complexity baseline keys consistently, backed by a regression test in `tests/test_package_release.py`.
- **Second-host clean-room PyPI & Bubblewrap verification**: Verified public PyPI installation, `neon-astra --doctor --json` (`bubblewrap: PASS`), and end-to-end `PASS` promotion + `BLOCKED` rejection under `--require-sandbox --require-review-isolation` on an independent Ubuntu 24.04.2 LTS host with working Bubblewrap namespaces (see [second-host-verification/summary.md](docs/validation/second-host-verification/summary.md)).
- **Promoted to Stable `5.1.1`**: Consolidates all `5.1.1-rc.1` and `5.1.1-rc.2` hardening (default strict structured JSON review verdicts, `shlex` Codex sandbox-bypass detection, persisted `.neon-astra/review-verdict-<run_id>.json` artifacts, Linux Landlock partial write-hardening with explicit boundary docs, Codex non-fatal stream error fix, refreshed multi-repo live Codex evidence, and the 30-pair / 60-sample blinded benchmark). Officially supported adapters remain **Shell** and **Codex CLI**; Claude Code and Gemini CLI remain **Experimental (fixture-only)**.

## 5.1.1-rc.2 Release candidate · 2026-12-19

- **Hardened Codex bypass detection & persisted review verdicts**: Upgraded `detect_codex_sandbox_bypass()` from substring checks to `shlex.split` argv parsing (`--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `-s`/`--sandbox=danger-full-access`, `-c`/`--config sandbox_mode=danger-full-access`). Every REVIEW run now persists its full structured JSON verdict (`verdict`, `reason_codes`, `findings`, `summary`) to `.neon-astra/review-verdict-<run_id>.json` and records the filename in the audit log.
- **Read-only inline diff projection & Landlock boundary clarity**: `--codex-review-prompt` automatically appends the bounded candidate `git diff` wrapped in `<untrusted-data-...>` when no inline diff is supplied, allowing read-only Codex reviews without `bwrap` or sandbox bypass. Documented explicitly in `SECURITY.md` that Linux Landlock restricts filesystem **writes only** (not reads or network).
- **Fixed Codex non-fatal advisory stream error bug**: Caught during 60-sample benchmarking — `codex-cli 0.177.4` non-fatal advisory `{"type":"error"}` items (such as `Reconnecting...`, `Falling back from WebSockets to HTTPS transport.`, and background `Codex could not update marketplace ...` timeouts) no longer override valid completed `PASS` verdicts; real `error` and `turn.failed` events continue to fail closed.
- **Refreshed `5.1.1-rc.2` live multi-repo & 30-pair (60-sample) blinded benchmark**: Re-ran live `codex-cli 0.177.4` (`gpt-6.3-astra`) across Python (`76933ab3`), Node.js (`78e9dc41`), and Go (`cc274bb4`) on `5.1.1-rc.2` defaults with zero sandbox bypasses, plus `validate_phase4.py` (12/12). Expanded the [blinded seeded-defect benchmark](docs/validation/ai-review-benchmark/summary.md) to **30 pairs (60 samples)** with archived raw [findings.json](docs/validation/ai-review-benchmark/findings.json): **30/30 defective blocked (TPR 100.0%, 95% CI [88.6%, 100.0%])**, **30/30 accurate defect-ID**, **12/30 clean blocked (FPR 40.0%, 95% CI [24.6%, 57.7%]; 6 high-severity edge cases + 6 medium boundary checks)**, **0/60 protocol failures**.

## 5.1.1-rc.1 Release candidate · 2026-12-19

- **Breaking (default policy)**: New runs now enforce structured 4-field JSON review verdicts by default (`require_structured_verdict = true`). Legacy plain-text Shell reviewers must pass `--no-require-structured-verdict` (or deprecated alias `--allow-legacy-verdict`, or `require_structured_verdict = false` in TOML; legacy regex path scheduled for removal in `v6.0.0`). Historical ledgers missing this field or with `false` keep legacy behavior on resume without silent backfill, and resume rejects policy conflicts.
- **REVIEW isolation & dual-dimension telemetry**: Added `--require-review-isolation` (accepts only Bubblewrap or Docker read-only snapshots for Shell REVIEW; fails closed when unavailable), Linux Landlock ABI >= 3 partial content-write hardening (`landlock_partial`) for local/inference REVIEW while preserving authenticated `CODEX_HOME`, and post-run worktree + Git metadata snapshot verification (`st_mode`, `st_size`, `st_ino`, `st_mtime_ns`, `st_ctime_ns`, `.git/HEAD`, refs) that rejects detected mutations as `REVIEW_MUTATED_CANDIDATE`. Audit entries now record `runner_isolation` and `codex_sandbox_bypass` independently.
- **Honest adapter scope & doc drift cleanup**: Officially supported adapters are **Shell** and **Codex CLI**; Claude Code and Gemini CLI are explicitly labeled **Experimental (fixture-only, unverified live)** across README, SKILL.md, CHANGELOG, and compatibility matrix. Updated `pyproject.toml` description to `"optional HMAC-chained audit logs"` and aligned `docs/validation/environment.md` to `5.1.1-rc.1` separating Shell (no account) from live Codex runs.
- **Blinded seeded-defect AI review pilot**: Published a [6-pair (12-sample) blinded pilot](docs/validation/ai-review-benchmark/summary.md) on live `codex-cli 0.177.4` (`gpt-6.3-astra`) with `landlock_partial` and `codex_sandbox_bypass = false`: **6/6 defective blocked (TPR 100.0%, 95% CI [61.0%, 100.0%])**, **2/6 clean blocked (FPR 33.3%, 95% CI [9.7%, 70.0%])**, **0/12 protocol failures**.

## 5.1.0-rc.1 Release candidate · 2026-12-19

- Built-in reviewers now request JSON. Use `--require-structured-verdict` to enforce it across resumes. Split run setup, workflow state, stage execution and rollback into separate modules.
- Froze v5 CLI, TOML and formula contracts at schema 5.0. Choose `--builder-adapter` and `--reviewer-adapter` or the corresponding underscore keys. Legacy commands and fallback chains remain supported.
- Added experimental (fixture-only, unverified live) Claude Code terminal result and Gemini CLI headless response parsers. Both report unverified identity when available. Shell markers remain self-reported. Only pinned direct Codex sessions qualify for verified trust.
- Bound explicit adapter settings on resume. Keep the original formula and commands. Pending rollback can restore an owned target without the verification backend. Concurrent changes require operator review.
- Fixed three live `codex-cli 0.177.4` integration bugs: removed `-s workspace-write` + `--approve-for-me` conflict, unwrapped npm `codex.js` to its native Linux ELF binary, and verified executables with sibling `codex-*` helpers in place instead of relocating to `/memfd`.
- Added PyPI-safe `neon_astra` namespace packaging with console entry points (`neon-astra`, `neon-astra-report`, `neon-astra-gate`, `neon-astra-mount`) and `.github/workflows/publish.yml` (OIDC Trusted Publishing).
- Published [validation evidence](docs/validation/README.md) including [live Codex multi-repo runs](docs/validation/codex-live-multi-repo/summary.md) (Python, Node.js, Go), a [single-sample seeded billing defect pilot](docs/validation/ai-review-real-bug/summary.md), and rollback/interrupted recovery drills.

## 5.0.5-rc · 2026-12-19

- Split the runner self-test, module validation, ledger hydration and Git ref transition into helpers. All four functions now meet the 100-line limit without baseline exceptions.
- Extracted Shell and Codex command planning, event decoding, usage and provenance evidence. Core retains execution and promotion policy. Existing CLI flags, fallback fingerprints and schema 5.0 checkpoints remain compatible.
- Restricted Codex approval to the final completed assistant message on stdout. Tool events, log-prefixed JSON and stderr cannot grant approval.

## 5.0.4-rc · 2026-12-19

- Added `workflow_runner.py init` for explicit TOML configuration and `--doctor --json` for runtime, filesystem and sandbox probes.
- Added network filesystem refusal with a recorded `--allow-network-fs` override. Ledger schema remains `5.0`.
- Added `--sandbox-backend auto`, verification-only `--require-sandbox`, per-class posture and pinned resume checks with rollback recovery.
- Added `workflow_report.py backup` with online WAL snapshots, coordinated external anchors, mandatory integrity and audit verification, and atomic file publication.

## 5.0.3-rc · 2026-12-19

- Added runner-generated verification receipts for LINT, TEST and QA and a deterministic Git diff reviewer.
- Added a temporary-repository promotion demo, lifecycle benchmark, Linux coverage reporting and adapter characterization tests.
- Documented Jev data sharing, platform and storage limits, and post-worktree promotion controls in English and Chinese.
- Running `verify_workflow_gate.py` without arguments now runs its self-test. The ledger schema remains `5.0`.

## 5.0.2-rc · 2026-12-18

- Declared the setuptools build backend and used MIT license metadata compatible with setuptools 68 and 77+. Documented how to run the skill from a checkout.
- Git tests now check whether the host honors repository configuration and reference transaction hooks before relying on them.
- Extended outbound redaction to standalone 64-character hex values and long digit sequences in quoted or assigned values.
- This remains a release candidate until real Codex + Gemini integration runs across multiple repositories are logged.

## 5.0.1-rc · 2026-12-18

- Standalone workflow gates check core sources and report when the optional tool library is absent. Explicit library paths are validated.
- Status, HTML reports and inspection verify the full audit chain when given a key or anchor. Other reads display `not_verified`.
- The optional Jev code projection redacts additional high-entropy values. Restricted Git environments can skip local configuration tests.
- Added MIT licensing, contributor guidance, CI and separate production and OSS bundles. Production retains design history. The ledger schema remains 5.0.

## 5.0.0

- Added bounded workflow graphs, approval checkpoints and journaled Git promotion recovery.
