---
name: neon-astra-dev-team
description: Pair Gemini 4 Neon (High) with local Codex CLI GPT-6.3 Astra for multi-model design, parallel Git worktrees, independent review and up to three optimization rounds. Use for Neon + Astra workflows or Architect/Dev/Reviewer routing. Exclude single-file edits, pure Q&A, standalone prompt rewriting and single-session Astra guardrails.
---
# Neon + Astra Dev Team (v5.1.1-rc.2)

In v5.1.1-rc.2, `scripts/workflow_runner.py` uses `na_core` for repository locking, SQLite WAL checkpoints, budgets and Git recovery. Neon runs in this Gemini session; Astra runs via local Codex CLI. Reserve approval for the operator. Same-user execution cannot enforce that separation.

## Run the workflow

Choose `--builder-adapter` and `--reviewer-adapter` independently, or set `builder_adapter` and `reviewer_adapter` in TOML. Pass the task with `--query`. Keep the corresponding command flag for shell and the optional prompt override for Codex. Omit selectors for legacy runs. Tool output and stderr cannot approve.

| Adapter | Review evidence on stdout | Identity and trust |
| --- | --- | --- |
| `codex` | Last completed assistant message in direct exec JSONL | Verified only with matching operator pins and a valid session |
| `claude` *(Experimental, fixture-only)* | Successful terminal Claude Code result | Reported model and session when present, unverified live |
| `gemini` *(Experimental, fixture-only)* | Headless response or final assistant deltas followed by success | Optional init markers, unverified live. Missing fields stay unknown |
| `shell` | Command verdict, including structured JSON | Self-reported markers or none |

Built-in reviewers request a JSON object in the final assistant message. Shell reviewers can write it to stdout. Use raw JSON or a `json` code fence. New runs require all four fields by default. Use `--no-require-structured-verdict` (or deprecated `--allow-legacy-verdict`, or `require_structured_verdict = false` in TOML) only for legacy plain-text Shell reviewers. Resume preserves the saved setting (including legacy behavior for older ledgers without this field) and rejects changes. Use `--require-review-isolation` to block REVIEW unless Bubblewrap or Docker runs it; local/inference REVIEW uses Linux Landlock partial write hardening when available plus a post-run metadata check and records `runner_isolation` and `codex_sandbox_bypass` independently.

```json
{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"Checks passed"}
```

Only `PASS` approves. An explicit `BLOCKED`, `REJECTED` or `FAIL` overrides approval.

The v5 CLI, config and formula contract keeps schema 5.0. Resume with identical formula, adapter settings, task and fallback commands. Pending rollback may run without verification capability. Stop for operator intervention if the target has moved. Core controls execution, budgets, reviewer independence, TTY approval and Git CAS.

1. **Prepare.** Pass `--formula` (`feature`, `bugfix`, `refactor`, `evolve`, or a TOML/JSON path) for defaults; config and CLI flags override it. Optional `--sync-main` fast-forwards a clean base on fresh runs. Optional `--clarify-cmd` and `--clarify-contract` pin agreed requirements before DESIGN/BASELINE.
2. **Design.** Neon (High) drafts `DESIGN.md` with ownership, constraints and measurable tests. Astra (High) audits read-only. Neon resolves blockers and locks the design (approval required to reopen). Use Persistent only with numbered criteria.
3. **Build.** Pre-declare ownership before starting with repeated `--module-claim api=src/api/` flags or a `module_claims` map. Give Astra (Medium/High) one worktree per `--module`. Untrusted child stages must never write directly to `state.db`. Each commit is checked against other modules' claims; `--enforce-claims` requires ownership of every changed file. Integrate clean commits and stop on conflicts.
4. **Verify.** Use `--lint-cmd` for an optional blocking lint gate. Supply `--test-cmd` before promotion (unless `--allow-untested-promote`), then optional `--qa-cmd`. Review the same candidate read-only with Neon (High), adding Astra (Xhigh) for core changes; return `BLOCKED` (with trigger/impact) or `PASS`. Use `--require-distinct-reviewer` for reviewer identity, or `--require-verified-provenance` to require trusted `codex exec --json` on every BUILD and REVIEW with a distinct reviewer session.
   Unpinned Codex never earns `verified_cli_json`. With `--require-verified-provenance`, supply `--trusted-codex-bin` or `--trusted-codex-sha256` (or config equivalents). Every supplied pin must match. The recorded model comes from operator `-m` or `config.toml`. JSONL provides no cryptographic model attestation.
5. **Recover or release.** Allow one failover on error/timeout (`--fallback-dev-cmd` before commit; `--fallback-review-cmd` only on an unchanged candidate without rejection). Inspect with `workflow_report.py status|html`, recover with `--resume ID`, promote locally via CAS, roll back on failed deploy checks and stop after three failed fix rounds.

## Admission and backup

Generate `neon-astra.toml` with `workflow_runner.py init [--output PATH] [--force]`. Review it before explicitly passing `--config PATH`. Run `--doctor --json` with the intended repo, database and anchor paths. Keep storage local. Only pass `--allow-network-fs` when accepting the recorded locking risk.

Use `--sandbox-backend auto --require-sandbox` for mandatory verification isolation. Inspect `policy.sandbox_posture` before trusting a run. Bubblewrap and Docker cover LINT, TEST, QA, deploy checks and Shell REVIEW; Shell BUILD remains local. Resume checks the pinned backend before further work and allows pending rollback recovery.

Run `workflow_report.py backup --db DB --output SNAPSHOT --verify` with the original HMAC key file when applicable. Add `--anchor-path PATH --anchor-output COPY` for coordinated external anchors. Preserve each verified pair separately from live state.

## Operator controls

- Choose a v5 JSON formula or v4 defaults. Repeat the same formula on resume. Transition limits stay finite when `--max-iterations 0` is set.
- Use `--sandbox-backend bubblewrap` or `--sandbox-backend docker --docker-image IMAGE` for offline checks. Local worktrees share host networking. Linux binary pins cover the executable snapshot. Interpreter dependencies remain separate.
- Set `--protected-branches`, `--protected-paths`, `--max-diff-files` or `--max-diff-bytes` for review before promotion. For `AWAITING_APPROVAL`, show the brief to the operator and stop. The operator inspects the candidate and runs `--resume RUN_ID --approve-checkpoint CHECKPOINT_ID` interactively. Never emulate confirmation. OS-level separation requires a dedicated agent account with `OsUserBackend`.
- Jev receives a limited summary by default. Enable `--jev-send-code` only with authorization for the destination. Untrusted data markers are delimiters. Only the runner's gates decide promotion.
- Resume after an interrupted Git transition to reconcile the journal. Investigate ref divergence and external effects manually. See [execution and recovery](README.md) for details.

For keyed audits, use at least 32 raw bytes in a 0600 key file. Pass `--audit-hmac-key-file` and `--audit-anchor-file` to runner and verifier. Both modes default off. Use `--fix-loop-mode shadow` for local observation or `enforce` for bounded repair. Jev uses a separate `--jev-mode` and requires an explicit endpoint. Use `--db` to keep the ledger outside worktrees; the tamper seal and audit hash chain detect mutations after steps and at the gate (use separate OS users for hard isolation). Keep edits minimal, validate inputs, reuse unchanged verification and get approval before publishing, spending or deploying. Mount <= 3 MCPs via `scripts/workflow_mount.py`, unmount after use and never persist secrets. For scored evolution, pair `--formula evolve` with `scripts/evolve_adapter.py` (`baseline` -> `run --commit` -> read-only `verify`). See `references/stage-contracts.md`, `references/orchestration-prompt.md` and `scripts/verify_workflow_gate.py`.
