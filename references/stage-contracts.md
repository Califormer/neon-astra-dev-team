# Stage Contracts, Routing & Acceptance Rubric

English | [简体中文](stage-contracts.zh-CN.md)

`scripts/workflow_runner.py` calls `na_core` to lock the repository, checkpoint stages in SQLite WAL at `.neon-astra/state.db` and integrate commits in a dedicated Git worktree. Use `scripts/verify_workflow_gate.py` with `--route` for routing or `--stage <design|module|optimization|release> --manifest <file> [--repo-root <path>]` for validation.

## v5.1.2 admission and recovery (schema 5.0)

The v5 contract fixes `--builder-adapter` and `--reviewer-adapter` independently. TOML uses `builder_adapter` and `reviewer_adapter`. Omit both to retain legacy command selection. Use `--query` for the task, for example `--builder-adapter claude --reviewer-adapter gemini --query 'Fix the parser' --test-cmd 'python3 -m unittest'`. Configure local CLI authentication and tool permissions first. Builders must commit. Provider edit modes can still deny Git commands.

| Adapter | Review evidence on stdout | Identity and trust |
| --- | --- | --- |
| `codex` | Last completed assistant message in direct exec JSONL | Verified only with matching operator pins and a valid session |
| `claude` | Successful terminal Claude Code result | Reported model and session when present, unverified |
| `gemini` | Headless response or final assistant deltas followed by success | Optional init markers, unverified. Missing fields stay unknown |
| `shell` | Command verdict, including structured JSON | Self-reported markers or none |

Built-in reviewers request a JSON object in the final assistant message. Shell reviewers can write it to stdout. Use raw JSON or a `json` code fence. Enable `--require-structured-verdict` or set `require_structured_verdict = true` in TOML to require all four fields. Otherwise legacy text such as `PASS` still works. Resume inherits the saved setting and rejects changes.

```json
{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"Checks passed"}
```

Only `PASS` approves by default. An explicit `BLOCKED`, `REJECTED` or `FAIL` overrides approval. To allow `BLOCKED` verdicts with lower-severity findings to proceed (e.g., logging `medium`-only findings without blocking promotion), pass `--review-block-severity {any,low,medium,high}` or set `review_block_severity` in TOML (default `any`, pinned on resume). Unknown/missing finding severities, empty `findings`, and `REJECTED`/`FAIL` verdicts always fail closed. When policy overrides a `BLOCKED` verdict, the original raw `BLOCKED` payload is preserved in `.neon-astra/review-verdict-<run_id>.json` and all overridden findings plus `review_policy_override: true` are recorded in the `REVIEW` `STEP_END` audit event.

Only shell accepts the corresponding `--dev-cmd` or `--review-cmd`. Only Codex accepts the corresponding `--codex-dev-prompt` or `--codex-review-prompt`, which overrides its generated prompt. Fallback commands retain their original command semantics. Tool output and stderr cannot approve review.

Upgrade with schema 5.0 unchanged. Supply the same formula, configuration, selectors, task and fallback chain on resume. A pending rollback checks ownership before restoring the ref and can finish without the pinned verification backend. If the target advanced, stop for operator review. See the [validation matrix](../docs/validation/compatibility-matrix.md).

Formula schema `5.0` admits a bounded graph with validated edges and predicates. Apply formula defaults, explicit config and preset, then CLI overrides. Resume binds graph and formula digests. Explicit adapter runs also bind both selectors, effective commands, Codex settings, pins and fallbacks to the audit record. Legacy runs retain their original command fingerprints.

Claude uses print mode with verbose stream JSON. Only a successful final result supplies text. Gemini uses headless stream JSON. Tool and user boundaries discard earlier deltas. A missing terminal result, malformed JSON, conflicting sessions or truncated stdout fails closed. Claude aggregate input includes cache reads and creation. Gemini aggregates use the larger of reported totals and per-model counts. Unreported costs cannot enforce a provider spending ceiling. Both run locally under the host user and rely on provider permissions. Neither satisfies verified provenance.

A direct Codex invocation requires a valid JSONL stream with one consistent session. Only the last completed `agent_message` on stdout can approve. Tool events, diagnostics and stderr cannot approve. An explicit rejection on either stream blocks approval. Shell actor markers are self-reported. Core binds verified sessions to the pinned executable and configured model, checks builder and reviewer independence, and enforces timeouts and budgets using measured elapsed time. Provider duration is informational. Adapters cannot grant TTY approval or update Git refs.

- `workflow_runner.py init [--output PATH] [--force]` writes a starter. Only explicit `--config PATH` overlays formula defaults. CLI flags take precedence.
- `--doctor [--json]` reports PASS, WARN, FAIL or UNKNOWN for runtime, storage and backend checks. INIT and RESUME reject detected network filesystems on the worktree, Git common directory, resolved DB or anchor unless `--allow-network-fs` is supplied.
- INIT resolves `--sandbox-backend auto` once, preferring Bubblewrap over configured Docker and finally local. Persist the concrete profile, `require_sandbox`, `allow_network_fs` and `sandbox_posture` in `policy_json` before constructing the backend. Posture records `requested`, `resolved`, `verification`, `agent_inference`, `shell_commands` and `selection_reason`.
- `--require-sandbox` fails without isolated LINT, TEST, QA and deploy-check capability. Bubblewrap and Docker leave shell BUILD/REVIEW and agent inference outside that boundary. RESUME verifies the ledger pin without reselection. A pending rollback can finish without starting a backend.
- `workflow_report.py backup --db DB --output COPY --verify` uses SQLite online backup. Supply the original key for HMAC and `--anchor-path PATH [--anchor-output COPY]` for a locked anchor snapshot. Integrity and audit-chain checks precede durable publication. Each file is atomic individually. Never rewind the live anchor.

## Design and release decisions

1. Neon (High) drafts `DESIGN.md` with constraints, ownership and testable acceptance criteria.
2. Astra (High) audits read-only, identifies gaps and proposes tighter constraints without editing the draft.
3. Neon (High) resolves blockers, finalizes and locks `DESIGN.md`. Reopening the lock requires approval.

Review the integrated commit identified by `NA_CANDIDATE_SHA`. Normal changes get Neon (High) only. For core changes or complex refactors, Neon (High) and Astra (Xhigh) review in parallel, read-only. Wait for both reports and combine their findings before returning one verdict.

REVIEW receives `NA_VERIFICATION_EVIDENCE_PATH` for TEST, falling back to QA then LINT when TEST is disabled. Without any configured verification the value is empty. Each executed check writes `.neon-astra/verification-<run_id>-<stage>.json` outside the candidate worktree with the stage, run ID, base and candidate SHAs, SHA-256 of the command, exit code, pass flag and timestamp. Compare the receipt with `NA_RUN_ID`, `NA_BASE_SHA` and `NA_CANDIDATE_SHA`. The [reference reviewer](../examples/review_gate.py) rejects missing or stale receipts. Same-user processes can modify these files.

**Ship unless blocking.** Only BLOCKING findings reject. Cite the trigger and impact for correctness defects, data safety risks and happy-path regressions. Style suggestions and nits are NON-BLOCKING and can ship. Emit `BLOCKED` for unresolved blockers or `PASS` otherwise. A failed required test, missing affirmative verdict or missing required review still stops promotion.

Mount Codex CLI and tool-library capabilities on demand only. Select at most three MCPs and unmount after use. Local promotion does not authorize publication. Never auto-push or auto-deploy production by default. Require explicit approval for either action.

## Runner configuration

Use `--formula feature`, `--formula bugfix`, `--formula refactor`, `--formula evolve` or `--formula ./team.toml` to supply workflow defaults. Built-ins set standard mode, timeouts and an iteration limit. Supply project commands separately. Settings from `--config` and its `--preset` override the formula, and explicit CLI flags win.

On a fresh run, `--sync-main` fetches the selected base branch from `origin` before recording the starting SHA. It requires a clean checkout and accepts only a fast-forward. A local branch already ahead stays ahead. Divergence stops the run without moving the branch. Sync is off by default and skipped on resume or when `origin` is absent. Use `sync_main = true` in TOML and `--no-sync-main` to override it.

Optional `--clarify-cmd` runs before DESIGN or BASELINE in a clean, detached worktree at `pre_merge_sha`. Leave it unchanged. A nonzero exit blocks design and records a failed CLARIFY checkpoint. Supply the command again to retry. Independently, `--clarify-contract PATH` accepts a nonempty regular file, rejects symlinks and pins its SHA-256 in run policy. Stages receive the absolute path in `NA_CLARIFY_CONTRACT` and digest in `NA_CLARIFY_SHA256`. Resumes recheck the digest.

Failed runs, rollbacks and circuit breakers append one JSON record per attempt to `.neon-astra/lessons.jsonl` with time, run ID, status, stage, error, mode and candidate SHA. Commands receive `NA_LESSONS_PATH` when a regular lessons file exists at startup. The runner refuses writes through symlinks. `workflow_mount.py unmount --purge-state` deletes the lessons along with the rest of the local state.

Supply `--test-cmd` on promotable runs, including resumes. Only `--allow-untested-promote` permits an untested run. After integration, TEST and optional `--qa-cmd` run in order on `NA_CANDIDATE_SHA` before independent REVIEW. Each command must exit zero and leave the candidate unchanged. Dry runs never promote.

DONE writes `.neon-astra/pr-evidence-<run_id>.md`. Use `--pr-evidence <path>` to choose a new file. `workflow_mount.py unmount --purge-state` removes the default reports and ledger. To verify a manifest against the ledger, pass `--state-db <path> --run-id <id>` to `verify_workflow_gate.py` or set `state_db` and `run_id` in the manifest. A passing, non-skipped TEST must match the run’s candidate and any manifest `candidate_sha`.

`python3 scripts/workflow_runner.py --config workflow.toml --preset ci --max-tokens 8000` reads TOML only when requested. Use CLI option names with underscores and a `modules` array for repeated `--module` flags. From lowest to highest priority, the layers are `[defaults]`, the selected `[presets.NAME]`, top-level options, `[overlay]`, then explicit CLI flags. CLI modules replace the configured list. Use `--no-keep-worktrees` or `--no-allow-noop-stages` to override a true setting.

```toml
[defaults]
modules = ["core"]
max_tokens = 4000

[presets.ci]
max_tokens = 6000
keep_worktrees = false

[overlay]
step_timeout_seconds = 120
```

## Parallel worktree coordination

The operator pre-declares paths before the runner launches any child. For example, add these flags to the runner command.

```bash
--module api --module-claim api=src/api/ --module-claim api=tests/test_api.py --enforce-claims
```

The equivalent JSON option is `{"module_claims":{"api":["src/api/","tests/test_api.py"]}}`. Untrusted child stages must never write directly to `state.db`. Changing claims during BUILD trips the seal. The operator can inspect ownership using `workflow_report.py claims --state-db PATH --run-id ID --json` and exchange interface updates with `notice` and `notices`. Keep secrets out of paths and payloads.

Cross-module edits always fail. With `--enforce-claims`, every changed path must belong to the editing module. BUILD and REVIEW can emit `ACTOR_MODEL` and `ACTOR_SESSION_ID` for self-reported identity. The runner blocks self-review. Use `--require-distinct-reviewer` to reject anonymous reviews.

## Recovery and failover

On resume, the runner verifies managed BUILD and integration worktree identities before aborting interrupted merges, rebases or cherry-picks. Each recovered worktree records `GIT_SELF_HEALED` with the aborted operations. Unrelated dirty files still block reuse.

Configure `--fallback-dev-cmd` or `--fallback-review-cmd` (TOML `fallback_dev_cmd` and `fallback_review_cmd`) for one alternate attempt after a nonzero exit or step timeout. The runner records `STAGE_FAILOVER` with primary usage and exit details. Each command counts toward iteration, time and usage limits. Supply the same command pair on resume to reuse a checkpoint.

- BUILD can retry only while its managed branch remains at the build base. The runner discards partial edits and untracked files, including ignored files, in that module's worktree before retrying. A completed commit is preserved.
- REVIEW can retry only on the unchanged candidate with no explicit rejection. A reviewer veto such as `BLOCKED` stops promotion even if the command also fails. A zero exit without an affirmative verdict fails the gate. The alternate reviewer must independently pass the same checks.

## Reports and human handoff

`python3 scripts/workflow_report.py status --state-db .neon-astra/state.db` shows the latest run, its checkpoints, usage and 20 recent audit events. Select a run with `--run-id ID`. Add `--json --watch --interval 2 --max-polls 10` for one JSON object per poll. Watch follows the selected run until it stops or reaches the poll limit. Use `html --state-db .neon-astra/state.db --out report.html` for an offline report with the full audit trail.

Use `pause`, `take-over --owner NAME` or `resume` with `--state-db PATH --run-id ID` and an optional `--reason TEXT`. In-flight commands can finish and record checkpoints. The runner stops at stage boundaries and checks again before promotion. After `resume` records `RESUMABLE`, rerun the original runner command with `--resume ID`.

`workflow_runner.py --max-iterations N` caps uncached stage starts across attempts and resumes. Each module build counts separately. Integration counts once per fresh integration. Skipped commands and cache hits cost no iterations. A blocked start records `TRIPPED_MAX_ITERATIONS` and exits with code 3. Raise the limit on resume or pass `0` to disable it. New runs default to unlimited.

## Auto-Routing (`--route`)

```bash
python3 scripts/verify_workflow_gate.py --route \
  --task-kind <docs|config|feature|refactor|bugfix|algorithm|optimization> \
  --module-count <N> --risk <low|medium|high> [--disjoint] [--has-dod] [--optimize]
```

- **Mode**: `optimization_loop` (`--optimize` or `task_kind=optimization`); `ultra` (`module_count>=2` + `--disjoint`); `persistent` (`--has-dod` + code task); else `standard`.
- **Dev Tier**: `medium` (`docs|config` when not `optimization_loop`); `max` (`algorithm` + `high` risk); `persistent` (mode `persistent`); else `high` (including `optimization_loop` R1–R2).
- **Astra tier when requested**: `max` (`algorithm` + `high` risk); `ultra` (`ultra` + `high` risk); else `xhigh` (Loop R3).
- **Red-Team**: `true` for `ultra`, `optimization_loop`, or `high` risk.
- **Runner Mapping**: `--route` emits executable `runner_mode` (`optimization_loop` | `standard`) and `runner_codex_tier` (`persistent` maps to `high`) for `workflow_runner.py`.

## Codex CLI (`gpt-6.3-astra`) Invocation (Zero API Keys)

| Role / Tier | Verified `codex exec` Args (`codex-cli 0.177.x`, `stdin=DEVNULL`) |
| --- | --- |
| Build (`medium`/`high`) | `-m gpt-6.3-astra -c model_reasoning_effort=<tier> -C <wt> -s workspace-write --ephemeral --approve-for-me --json` |
| Review (`xhigh`) | `-m gpt-6.3-astra -c model_reasoning_effort=xhigh -C <integ_wt> -s read-only --ephemeral -c 'approval_policy="never"' --json` |

## Gate Schemas

The standalone release manifest verifier requires two rounds. Use it for the two-reviewer path. Normal changes use the runner's single affirmative review gate. The separate optimization R3 contract still applies to optimization loops.

- **Design (`stage1_design.json`)**: `stage: "design"`, distinct `architect_model` & `design_reviewer_model`, non-empty `design_doc_path`, `design_review_verdict: "APPROVED"`, `open_blockers: 0`, `requirements_locked: true`.
- **Module (`stage2_module.json`)**: `stage: "module"`, `module_name`, `worktree_isolated: true`, `worktree_path` (`.git` `gitdir:` pointer), distinct `developer_model` & `module_acceptor_model`, non-empty `allowed_files`/`modified_files` (with `--repo-root`, actual `git diff` + `git status` paths—including deletions and renames—are verified against `allowed_files`), `test_command`, `test_exit_code: 0`, `skipped_tests: 0`, `evidence_output`. `Persistent` adds `completion_criteria`, `independent_quality_audit_passed: true`, `no_unapproved_spend_or_publish: true`. `Ultra` adds collision-free `peer_worktrees`.
- **Optimization (`stage_optimization.json`)**: `stage: "optimization"`, `worktree_isolated: true`, `worktree_path`, `baseline_recorded: true`, `baseline_test_exit_code: 0`, `1 <= rounds_completed <= 3`, `max_rounds: 3`, `auto_stopped: true`, distinct `round_commits` (verified in live git history under `--repo-root`), independent R3 (`round3_reviewer_model != round1_2_developer_model`, OR both `developer_session_id` and `round3_session_id` provided and unequal + senior `round3_reasoning_tier` in `xhigh`/`max`), `tests_deleted: 0`, `skipped_tests: 0`, `final_test_exit_code: 0`, `browser_test_exit_code: 0` if `ui_changed`, `report_sections_complete: true`, non-empty `report_path`.
- **Release (`stage3_release.json`)**: `stage: "release"`, `round1_acceptor_model` (Neon) != `developer_model` (Astra), independent R2 (`round2_reviewer_model != developer_model`, OR both `developer_session_id` and `round2_session_id` provided and unequal + senior `round2_reasoning_tier` in `xhigh`/`max`/`ultra` while `round1 != round2`), `round1_verdict: "PASS"`, `round2_verdict: "PASS"`, `test_exit_code: 0`, `skipped_tests: 0`, `deploy_check_exit_code: 0`, `unresolved_blockers: 0`, `fix_rounds_used <= min(max_fix_rounds, 3)`, `release_tag`, `release_notes_path`.
- **Capability Discovery (optional)**: `capability_discovery: {selected_mcp_count <= 3, secrets_on_disk: false}`.

## Production Acceptance Rubric (`workflow_runner.py`)

Exit codes: `0` DONE | `1` FAILED/LOCKED | `2` USAGE | `3` CIRCUIT_BREAKER | `4` `BLOCKED_MERGE_CONFLICT` | `5` `ROLLED_BACK`.

1. **SQLite WAL + Repo Lock**: Atomic single-transaction stage+usage+audit commits in `.neon-astra/state.db`; exclusive `flock` blocks concurrent runs.
2. **Parallel Worktrees & Atomic Integration**: Modules build in parallel worktrees (clean commit required; uncommitted edits fail loudly with worktree preserved) and merge in a dedicated `_integrate` worktree; conflicts leave target branch 100% untouched.
3. **Integrated Review & Verdict Gate**: Review runs inside `_integrate` against `NA_CANDIDATE_SHA`; `BLOCKED`/`REJECTED`/`FAIL` output rejects even on exit `0`.
4. **Tamper-Proof Resume**: Checkpoints bind `cmd_fingerprint`, `input_sha`, `commit_sha` and command `stdout_sha256` and preserve `original_limits` alongside any audited `--resume` limit overrides; terminal `DONE`/`ROLLED_BACK` runs cannot be resumed.
5. **Process-Group Breakers & CAS Rollback**: `start_new_session=True` + `os.killpg` reaps child trees; shared cumulative wall clock + post-execution token/cost checks cover all stages including `deploy_check`; atomic `git update-ref` CAS promotes and rolls back without mutating unrelated checkouts.

## OpenEvolve Integration (`--formula evolve`)

For scored algorithm, kernel, heuristic or prompt evolution, route with `verify_workflow_gate.py --route --task-kind algorithm --evolve` (or `--interactive-evolve` for zero-key Neon `openevolve-step` Ask-Tell) and pair `--formula evolve` with `scripts/evolve_adapter.py`:

```bash
python3 scripts/workflow_runner.py --repo <repo> --formula evolve --module kernel \
  --design-cmd "python3 scripts/evolve_adapter.py baseline --program kernel.py --evaluator evaluator.py" \
  --dev-cmd "python3 scripts/evolve_adapter.py run --program kernel.py --evaluator evaluator.py --profile daily --iterations 20 --commit" \
  --test-cmd "python3 -m unittest discover -s tests" \
  --qa-cmd "python3 scripts/evolve_adapter.py verify --program kernel.py --evaluator evaluator.py" \
  --review-cmd "<independent Neon/Astra read-only anti-cheat review>"
```

- `baseline` verifies balanced `EVOLVE-BLOCK-START`/`EVOLVE-BLOCK-END` markers, evaluates the seed program's finite `combined_score`, and pins `evaluator.py` SHA-256 in `<repo>/.neon-astra/evolve-state.json`.
- `run` invokes `openevolve-run` (resolving `PATH` and `~/.local/bin`), independently re-evaluates the best candidate against the pinned evaluator, rejects non-improving candidates without mutating `--program`, and commits only `--program` when `--commit` is set.
- `verify` runs read-only during QA to confirm `evaluator.py` is unchanged and the integrated candidate strictly improves over baseline. On promotion, `.neon-astra/pr-evidence-<run_id>.md` automatically records the baseline-to-best delta.

## Trust boundaries

- **Claims** cover exact files and directory prefixes on segment boundaries. Git’s `core.ignorecase` controls case folding for overlap checks and commit diffs, including both sides of a rename. Absolute paths, globs, traversal and any case variant of a `.git` component are invalid.
- **Actor evidence** comes from direct `codex exec --json` invocations. The runner records the resolved executable path and SHA-256. Unpinned Codex always yields `unverified_cli_json` for recognized sessions, even in system directories. To earn `verified_cli_json` under `--require-verified-provenance`, supply an explicit `--trusted-codex-bin PATH` or `--trusted-codex-sha256 HEX` pin (or the corresponding config option). When both are set, both must match. A path pin trusts replacement at that path. Prefer a digest for immutable builds. Pins control verification, not permission to execute commands.
- **Strict checks** apply to every BUILD module and REVIEW. Pass `--require-verified-provenance` to the runner and to the gate with `--state-db PATH --run-id ID`. Use `-m`, `--model` or `-c model=...` to identify the model. Otherwise the runner checks the top-level model in `$CODEX_HOME/config.toml` or `~/.codex/config.toml`. This model label reflects operator settings. `codex exec --json` does not cryptographically attest it. Codex CLI 0.177.4 reports the thread ID in `thread.started`. Only that event, `session.started`, `turn.completed` and `response.completed` supply JSONL identity evidence. Custom stdout remains unverified.
- **Ledger integrity** covers run columns, checkpoints, claims and audit events during execution. First writable open migrates older ledgers as SHA-256. The gate checks every link and the per-run count and head. It cannot authenticate arbitrary checkpoint or policy edits after exit.
- **Keyed audits** use `--audit-hmac-key-file PATH` (or `NA_AUDIT_HMAC_KEY_FILE`) for HMAC-SHA256 on new runs. Mode must be exactly 0600. Use at least 32 random bytes. The entire nonempty file is the key, including any newline. Unkeyed runs use SHA-256. Supply the same options for resume, report handoff commands and gate verification. A missing or incorrect key fails verification of a signed chain.
- **External anchors** use `--audit-anchor-file PATH`. The runner atomically replaces a JSON map of run IDs to count, head, algorithm and timestamp after SQLite commits. Pass this file to the gate to detect a replaced or truncated ledger. Read-only checks reject stale anchors. Resume or the explicit repair command can recover a valid one-event gap.
- **Isolation** requires the key file (`chmod 600`), external anchor, Jev credentials and ledger outside untrusted child worktrees. Use `--db` for the runner and `--state-db` for the report and gate. Same-UID children can read keys or rewrite both stores. Hard protection requires separate OS users or container isolation denying children access to these files and the parent process.

## Fix loop and optional advisory

Both modes default off. The deprecated `--control-plane-mode` controls only `--fix-loop-mode`. Local shadow records observations. Enforce retries fixable failures up to three rounds and stops repeated failures or diffs. Command lint detects some mistakes and cannot isolate a subprocess.

Use `--jev-mode shadow` to observe or `advisory` to permit escalation and interruption. Supply `--jev-endpoint` or `JEV_BASE_URL`. Advisory also requires `JEV_API_KEY` or a 0600 `--jev-env-file`. The client sends a bounded summary, never the command or diff. It cannot approve a candidate, retry a build or skip a gate. Network failures escalate unless `--jev-on-error local_fallback` is selected.

Run `python3 scripts/harness_distill.py --db PATH --min-hits 3 --max-rules 30` to replay all recorded patterns. An optional `--policy PATH` supplies existing `rules` with `gate`, `pattern` and `action`. The JSON report counts observations and cache hits, rejects contradictory outcomes and includes existing rules in its budget. Review proposals manually. No policy is modified.
