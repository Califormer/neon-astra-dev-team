# Changelog

English | [简体中文](CHANGELOG.zh-CN.md)

## 5.1.0-rc.1 Release candidate · 2026-12-19

- Built-in reviewers now request JSON. Use `--require-structured-verdict` to enforce it across resumes. Split run setup, workflow state, stage execution and rollback into separate modules.
- Froze v5 CLI, TOML and formula contracts at schema 5.0. Choose `--builder-adapter` and `--reviewer-adapter` or the corresponding underscore keys. Legacy commands and fallback chains remain supported.
- Added Claude Code terminal results and Gemini CLI headless responses. Both report unverified identity when available. Shell markers remain self-reported. Only pinned direct Codex sessions qualify for verified trust.
- Bound explicit adapter settings on resume. Keep the original formula and commands. Pending rollback can restore an owned target without the verification backend. Concurrent changes require operator review.
- Fixed three live `codex-cli 0.177.4` integration bugs: removed `-s workspace-write` + `--approve-for-me` conflict, unwrapped npm `codex.js` to its native Linux ELF binary, and verified executables with sibling `codex-*` helpers in place instead of relocating to `/memfd`.
- Added PyPI-safe `neon_astra` namespace packaging with console entry points (`neon-astra`, `neon-astra-report`, `neon-astra-gate`, `neon-astra-mount`) and `.github/workflows/publish.yml` (OIDC Trusted Publishing).
- Published [validation evidence](docs/validation/README.md) including [live Codex multi-repo runs](docs/validation/codex-live-multi-repo/summary.md) (Python, Node.js, Go), a [live AI reviewer catching 3 real billing bugs](docs/validation/ai-review-real-bug/summary.md), and rollback/interrupted recovery drills.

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
