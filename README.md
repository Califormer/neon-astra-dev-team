# Neon + Astra Dev Team 5.1.1

English | [简体中文](https://github.com/Califormer/neon-astra-dev-team/blob/main/README.zh-CN.md)

[![CI](https://github.com/Califormer/neon-astra-dev-team/actions/workflows/ci.yml/badge.svg)](https://github.com/Califormer/neon-astra-dev-team/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/neon-astra-dev-team?color=blue)](https://pypi.org/project/neon-astra-dev-team/)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
[![License MIT](https://img.shields.io/badge/License-MIT-green)](https://github.com/Califormer/neon-astra-dev-team/blob/main/LICENSE)
[![Release 5.1.1](https://img.shields.io/badge/Release-5.1.1-blue)](https://github.com/Califormer/neon-astra-dev-team/blob/main/CHANGELOG.md)

Build in isolated Git worktrees, test the integrated candidate and require a review verdict before local promotion. SQLite checkpoints let you inspect progress and resume interrupted runs. The core uses only the Python standard library. It requires POSIX, Python 3.11+, SQLite 3.35+ and Git.

**Neon** (Architect), **Astra** (Builder/Implementer) and **Reviewer** are pluggable roles. The architect defines the design and acceptance criteria, the builder commits changes and the reviewer checks the candidate read-only. Any CLI or shell agent that follows the [stage contracts](https://github.com/Califormer/neon-astra-dev-team/blob/main/references/stage-contracts.md) can fill a role. Direct Codex integration, Jev and the companion tool library are optional.

## Status

- **What `5.1.1` Stable means**: CLI flags, TOML configuration, v5 formula schema, and SQLite ledger schema (`5.0`) are frozen and covered by automated tests and gate self-tests.
- **Adapter support**: Officially supported and live-verified adapters are **Shell** and **Codex CLI**. Claude Code and Gemini CLI adapters remain **Experimental (fixture-only, unverified live)**.
- **Current validation & adoption limits**: All live Codex multi-repo runs and the 30-pair (60-sample) synthetic benchmark (`40%` clean-group block rate under PoC audit; see [benchmark summary](https://github.com/Califormer/neon-astra-dev-team/blob/main/docs/validation/ai-review-benchmark/summary.md)) were run by a single maintainer. Clean-room PyPI and Bubblewrap verification was performed on a separate Linux host by the same maintainer; there are no independent third-party production user reports yet.

## Why Neon-Astra & Comparison

After worktree isolation, which commit can reach the target branch? Neon-Astra checks the integrated candidate and requires an explicit affirmative verdict. Compare-and-swap (CAS) promotion checks that the target still points to the expected base. Crash-safe Saga recovery reconciles journaled operations with live refs before resuming or rolling back. An optional HMAC-chained audit ledger and external anchor let operators verify the history.

| Project | Workflow focus |
| --- | --- |
| [Claude Squad](https://github.com/smtg-ai/claude-squad) | Manage parallel terminal sessions and inspect changes. |
| [Vibe Kanban](https://github.com/BloopAI/vibe-kanban) | Organize tasks and review agent changes on a board. |
| [Container Use (Dagger)](https://github.com/dagger/container-use) | Run and inspect agent work in containerized environments. |
| [Agent Orchestrator (Composio)](https://github.com/ComposioHQ/agent-orchestrator) | Coordinate agents across issues, pull requests and CI feedback. |
| [SwarmGit](https://github.com/rjben/swarm-git) | Give each agent a separate Git branch and worktree. |
| [VNX](https://github.com/Vinix24/vnx-orchestration) | Combine deterministic gates, second-model review, human decisions and dispatch receipts. |

## Installation & Quickstart

Install `neon-astra-dev-team` directly from [PyPI](https://pypi.org/project/neon-astra-dev-team/):

```sh
pip install neon-astra-dev-team
neon-astra --doctor --json
```

Installed console entry points: `neon-astra`, `neon-astra-report`, `neon-astra-gate`, and `neon-astra-mount`.

Or run directly from the root of a checkout or extracted release as an ordinary user:

```sh
bash examples/quickstart_demo.sh
```

The [demo](https://github.com/Califormer/neon-astra-dev-team/blob/main/examples/quickstart_demo.sh) promotes a greeting to local `main` in a temporary repository. It then tries a protected path, an oversized change and a missing receipt. Expect three `BLOCKED` verdicts. The script checks the target ref after each attempt and removes the repository on exit.

The [reference reviewer](https://github.com/Califormer/neon-astra-dev-team/blob/main/examples/review_gate.py) compares the base and candidate commits and reads the runner's receipt outside the candidate worktree. It ignores builder-supplied reports and never reruns tests outside the verification sandbox. It protects `.github/workflows/` and `SECURITY.md`, caps additions plus deletions at 500 lines and blocks binary diffs. Repeat `--protected-prefix` to replace the defaults and set `--max-diff-lines` to change the cap. Run the script from a trusted checkout and add project-specific acceptance checks.

## Platform & Storage Constraints

POSIX only. On Windows use WSL2. Keep SQLite WAL on a local filesystem, never NFS or SMB. The default `local` backend adds friction against mistakes and provides no cryptographic isolation. A same-user process can rewrite receipts.

## Configure and check a repository

```sh
python3 scripts/workflow_runner.py init --output neon-astra.toml
python3 scripts/workflow_runner.py --doctor --json --repo . --db .neon-astra/state.db
python3 scripts/workflow_runner.py --config neon-astra.toml --sandbox-backend auto --require-sandbox --allow-noop-stages
```

`init` defaults to `neon-astra.toml` and requires `--force` to replace it. Review executable commands before using `--config PATH`. No repository file loads automatically. Formula defaults apply first, followed by the explicit config and preset, then CLI options.

`--doctor` checks Python 3.11+, Git worktrees, SQLite WAL, Bubblewrap namespace execution and Docker daemon readiness. Use `--docker-image IMAGE` to check a local image. A missing optional backend produces WARN. FAIL blocks admission, and UNKNOWN means the filesystem could not be identified. The runner checks the worktree, Git common directory, resolved database and optional `--audit-anchor-file` before opening the ledger. Detected network mounts require an explicit `--allow-network-fs` on each invocation. This recorded exception cannot guarantee WAL or lock safety.

`auto` tries Bubblewrap, then Docker with an explicit local image, then local execution. `--require-sandbox` alone requests automatic selection and forbids local verification. Bubblewrap and Docker isolate TEST, QA, LINT, deploy checks and Shell REVIEW using a read-only snapshot. Shell BUILD runs locally. The reference Git reviewer needs the local worktree and verification receipt, which the offline snapshot excludes. Inspect `policy.sandbox_posture` for the decision and execution classes. Resume rechecks the pinned profile and stops if it fails. Pending rollback can still complete.

### Back up a running workflow

```sh
python3 scripts/workflow_report.py backup --db .neon-astra/state.db --output snapshot.db --verify
```

For keyed ledgers pass the same `--audit-hmac-key-file`. For external anchors add `--anchor-path PATH` and optionally `--anchor-output FILE` (default `snapshot.db.anchor.json` for this example). SQLite online backup captures committed WAL changes under the anchor lock. Integrity and audit checks always run. `--verify` prints confirmation. Use fresh destinations for each pair. Each file is synced and replaced atomically, but a crash can interrupt publication between files. Keep matching snapshots together and never restore an old anchor over the live one.

## CLI quick reference

Run scripts from `scripts/` with `python3 -B`. Each accepts `--help`. For `workflow_runner.py`, CLI flags override configuration and formula defaults. Each switch marked ± also accepts the negative form, for example `--no-sync-main`.

| Runner group | Options |
| --- | --- |
| Configuration | `--formula`, `--config`, `--preset`, `--mode`, `--query` |
| Repository and state | `--repo`, `--base-branch`, ± `--sync-main`, `--db`, `--resume ID`, `--inspect [ID]`, ± `--keep-worktrees` |
| Architecture and build | `--clarify-contract`, `--clarify-cmd`, `--design-cmd`, `--module NAME` (repeatable), `--dev-cmd`, `--fallback-dev-cmd` |
| Ownership | `--module-claim NAME=PATH` (repeatable), ± `--enforce-claims` |
| Checks and release | `--test-cmd`, `--lint-cmd`, `--qa-cmd`, `--review-cmd`, `--fallback-review-cmd`, `--deploy-check-cmd`, `--pr-evidence` |
| Gate policy | ± `--require-distinct-reviewer`, ± `--require-verified-provenance`, ± `--allow-untested-promote`, ± `--allow-noop-stages` (dry run) |
| Approval | `--protected-branches`, `--protected-paths`, `--max-diff-files`, `--max-diff-bytes`, `--approve-checkpoint` |
| Audit | `--audit-hmac-key-file`, `--audit-anchor-file` |
| Limits | `--max-wall-seconds`, `--step-timeout-seconds`, `--max-tokens`, `--max-iterations`, `--max-cost-usd` |
| Execution | `--sandbox-backend`, `--docker-image`, `--sandbox-user`, `--allow-env` |
| Direct Codex | `--codex-dev-prompt`, `--codex-review-prompt`, `--codex-bin`, `--codex-tier`, `--codex-model`, `--trusted-codex-bin`, `--trusted-codex-sha256` |
| Repair and context | `--fix-loop-mode`, `--control-plane-mode` (deprecated), `--distilled-rules` |
| External Jev | `--jev-mode`, `--jev-endpoint` (alias `--jev-url`), `--jev-model`, `--jev-env-file`, `--jev-timeout-ms`, `--jev-on-error`, ± `--jev-send-code` |
| Diagnostics | `--version`, `--self-test` |

### Reports and supporting commands

All `workflow_report.py` commands require `--state-db PATH`. Reads default to the latest run for status and HTML. Supply `--run-id ID` for a specific run. Mutations require a run ID.

| Command | Options |
| --- | --- |
| `status` / `html` | Both take the audit flags above. Status supports `--json`, `--watch`, `--interval`, `--max-polls`. HTML requires `--out`. |
| `pause`, `take-over`, `resume`, `repair-anchor` | Audit flags, `--reason`. Takeover requires `--owner`. |
| `claim` / `notice` | `--module` plus repeated `--path` for claims or `--topic` and `--payload` for notices |
| `claims` / `notices` | Optional `--run-id`, `--json` and, for notices, `--topic` |
| `verify_workflow_gate.py --route` | `--task-kind`, `--module-count`, `--risk`, `--disjoint`, `--has-dod`, `--optimize`, `--evolve`, `--interactive-evolve` |
| `verify_workflow_gate.py --stage` | `--manifest`, `--repo-root`, `--state-db`, `--run-id`, both audit flags and both reviewer provenance switches |
| `verify_workflow_gate.py --self-test` | `--core-root`, `--tool-library-dir` (alias `--tool-library-root`) |
| `workflow_mount.py` | `--workspace` for `mount`, `status` and `unmount`. Mount takes `--clients`, `--auth-mode`, `--no-git-exclude`. Unmount's `--purge-state` deletes the ledger. |
| `harness_distill.py` | `--db`, `--policy`, `--max-rules`, `--min-hits` |
| `evolve_adapter.py` | `baseline`, `run` and `verify` use `--program`, `--evaluator`, `--state-file`, `--timeout`. Run and verify take `--min-delta`, `--allow-tie`. Run also takes `--mode`, `--profile`, `--config`, `--iterations`, `--openevolve-bin`, `--output-dir`, `--eval-timeout`, `--commit`. |
| `package_release.py` | `--oss`, `--output`, `--tool-library-root` (alias `--tool-library-dir`) |

## Execution boundaries

The v5 contract fixes `--builder-adapter` and `--reviewer-adapter` independently. TOML uses `builder_adapter` and `reviewer_adapter`. Omit both to retain legacy command selection. Use `--query` for the task, for example `--builder-adapter claude --reviewer-adapter gemini --query 'Fix the parser' --test-cmd 'python3 -m unittest'`. Configure local CLI authentication and tool permissions first. Builders must commit. Provider edit modes can still deny Git commands.

| Adapter | Review evidence on stdout | Identity and trust |
| --- | --- | --- |
| `codex` | Last completed assistant message in direct exec JSONL | Verified only with matching operator pins and a valid session |
| `claude` *(Experimental, fixture-only)* | Successful terminal Claude Code result | Reported model and session when present, unverified live |
| `gemini` *(Experimental, fixture-only)* | Headless response or final assistant deltas followed by success | Optional init markers, unverified live. Missing fields stay unknown |
| `shell` | Command verdict, including structured JSON | Self-reported markers or none |

Built-in reviewers request a JSON object in the final assistant message. Shell reviewers can write it to stdout. Use raw JSON or a `json` code fence. New runs require all four fields by default. For a legacy text reviewer, use `--no-require-structured-verdict` or `require_structured_verdict = false` in TOML. The `--allow-legacy-verdict` alias is deprecated. Resume preserves the saved policy, including legacy behavior for older ledgers without this field, and rejects changes.

Use `--require-review-isolation` to block REVIEW unless Bubblewrap or Docker runs it. This setting is pinned on resume. Local and inference reviews use partial Landlock write restrictions when available on Linux, plus a post-run metadata check. Landlock cannot prevent operations such as `chmod`. REVIEW records `runner_isolation` and `codex_sandbox_bypass` independently.

```json
{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"Checks passed"}
```

Only `PASS` approves. An explicit `BLOCKED`, `REJECTED` or `FAIL` overrides approval.

Only shell accepts the corresponding `--dev-cmd` or `--review-cmd`. Only Codex accepts the corresponding `--codex-dev-prompt` or `--codex-review-prompt`, which overrides its generated prompt. Fallback commands retain their original command semantics. Tool output and stderr cannot approve review.

Upgrade with schema 5.0 unchanged. Supply the same formula, configuration, selectors, task and fallback chain on resume. A pending rollback checks ownership before restoring the ref and can finish without the pinned verification backend. If the target advanced, stop for operator review. See the [validation matrix](https://github.com/Califormer/neon-astra-dev-team/blob/main/docs/validation/compatibility-matrix.md).

Adapters prepare commands and decode evidence. Core controls process execution, budgets, sandboxing, executable pins, trust, reviewer independence, operator approval and Git promotion. Schema 5.0 and command fingerprints are unchanged, so existing checkpoints can resume with the same configuration.

Run only trusted stage commands. The runner disables hooks and FSMonitor on its own Git calls. Commands supplied to stages can launch their own Git processes. Command lint catches some dangerous mistakes. A worktree shares the Git database and the operator's OS identity.

Children inherit basic user, locale, path and temporary-directory settings and Git identity/configuration variables. Use `--allow-env NAME,OTHER_NAME` to opt in to passing specific additional variables to stages. Keep credentials out of the child environment. Same-UID processes may still read files and inspect or change other processes. Use a separate OS identity or external isolation to protect sensitive files.

### Execution profiles

The default `--sandbox-backend local` uses host networking and the same OS user. For offline TEST, QA, lint and deployment checks, select `bubblewrap` or `docker --docker-image IMAGE` (local image, no pull). These Linux profiles run against a read-only snapshot of regular tracked files with a temporary writable /tmp. Git administration, operator home, the ledger, sockets and untracked files are excluded. Keep secrets out of source and trusted runtime images. Unsupported requests fail closed. Codex inference retains network access and its own sandbox and approval flags. Operator-supplied shell commands are trusted.

`--sandbox-backend os-user --sandbox-user USER` requires a privileged supervisor, Bubblewrap for verification, and a pre-provisioned unprivileged account with its own model login and appropriate worktree access. Restrict ledger, key and anchor access to the supervisor. Direct Codex execution uses a sealed, hash-checked file descriptor through Linux procfs. This guarantee requires Linux. A `#!` interpreter, imported dependencies and launcher-relative paths remain outside the binary pin.

Automatic retries are limited to three attempts on a pinned direct invocation with a pre-session transport error, a clean unchanged checkout and budget headroom. Each attempt and delay consumes the original deadline. Explicit operator fallback is separate and can discard a failed builder's uncommitted changes. Invalid JSONL produces only a failure receipt.

## Independent controls

Both controls default to `off`. The local `--fix-loop-mode shadow|enforce` observes or enforces the three-round repair limit and detects repeated failures. The deprecated `--control-plane-mode` alias affects only this loop.

## What is Jev? (Optional External Control Plane)

Jev evaluates stage metadata and returns guidance. It is disabled by default. The runner makes zero outbound Jev requests unless you enable a remote mode and explicitly configure `--jev-url` or an equivalent endpoint below. Agents and shell commands control their own network traffic.

`--jev-mode shadow|advisory` explicitly enables optional remote evaluation. Configure `--jev-endpoint` (alias `--jev-url`, config `jev_endpoint` or `jev_url`) or set `JEV_BASE_URL`. CLI overrides config, then environment. A host or /v1 base resolves to /v1/systemone. Use HTTPS except for loopback tests. Process `JEV_API_KEY` takes precedence over the assignment in `--jev-env-file`. Set file permissions to exactly 0600.

Jev is an optional external service. Enabling it sends data to the configured provider and may incur charges under its terms. Check the provider's retention policy before enabling it.

Advisory requires credentials. Shadow records results without controlling execution. The remote input contains a short summary of stage outcomes, counts and selected failure identifiers. By default, source, raw output and failure hashes stay local. Explicit `--jev-send-code` adds bounded, redacted diff hunks and test output. Binary, symlink or ambiguous evidence is withheld. The ledger records the endpoint, schema, model, consent, exact body hash and byte count. Advisory can request a pause for review. Local gates still decide promotion. The default outage policy escalates. Select `--jev-on-error local_fallback` to keep local decisions during an outage.

**Outbound redaction boundaries.** With `--jev-send-code`, the projector limits diff hunks to 4,096 characters and test output to 2,048 after filtering. It masks known credential formats, sensitive assignments, PEM blocks and absolute paths. It also masks standalone 64-character hexadecimal strings, including checksums, and runs of 16 or more digits in quoted or assigned values, including numeric IDs. Quoted or assignment-like tokens of at least 16 characters are screened for Shannon entropy of 3.8 bits per character or higher. The entropy check alone exempts 40-hex Git IDs, UUIDs, common identifier patterns and ordinary file paths. High-entropy nonsecrets can trigger redaction. Short, split, encoded, low-entropy or identifier-shaped secrets and personal data may survive. Only opt in for content already approved for the endpoint.

Use `--lint-cmd` to require a successful lint checkpoint. The repair loop compares compatible unittest or pytest summaries by exit success, failure count and then configured lint errors. Two stagnant rounds trigger one recheck. Unrecognized results retain signature and diff repeat detection. Only a successful command satisfies a gate.

Generated Codex prompts use stage-scoped context. `--distilled-rules PATH` reads a harness_distill report and selects matching rules within a conservative 512-byte token budget. Random markers delimit untrusted data. They provide no prompt-injection guarantee.

## Formulas and transition limits

Use `--formula feature`, `bugfix`, `refactor`, `evolve`, or a local formula path. Existing v4 defaults still work. The [feature formula](https://github.com/Califormer/neon-astra-dev-team/blob/main/formulas/feature.json) shows the v5 JSON schema. Repeat the same formula and execution profile on resume.

Every v5 graph has an integer `max_transitions` (default 256). The audit ledger counts stage starts, including transport attempts, and graph edges, including retries, rechecks and resumes. `--max-iterations 0` disables only the separate stage invocation limit. An exhausted graph stops with `TRIPPED_GRAPH`. Safety rollback remains available.

The mandatory path runs from INIT through BUILD, VERIFY and RELEASE to DONE. VERIFY can retry BUILD or recheck VERIFY. An edge can include a `when` predicate, for example `{"op":"gt","field":"fail_count","value":1}` on the retry edge. Use `eq` or `in` on string fields `mode`, `event`, `stage` or integer fields `round`, `fail_count`. Integer fields also support `gt`. Missing metrics fail the predicate. Formulas cannot skip required checks or execute expressions. The runner pins the formula digest on first execution.

## Human approval

Use comma-separated globs with `--protected-branches 'main,release/*'` and `--protected-paths 'src/auth/**,infra'`. Set `--max-diff-files N` or `--max-diff-bytes N` to pause when a candidate exceeds that threshold. Byte count includes the binary Git patch. Advisory escalation can also pause a run before review.

When the runner returns `AWAITING_APPROVAL` (exit 3), inspect the deterministic brief and the actual diff. Use the same checkout, database, formula, budget and security options. Repeat any commands needed for incomplete gates. For a protected release using default settings, run the following from the repository root.

```sh
python3 -B /path/to/scripts/workflow_runner.py --repo . \
  --resume "$RUN_ID" --approve-checkpoint "$CHECKPOINT_ID"
```

Confirm by typing the checkpoint ID on an interactive TTY. Approval expires after one hour. The binding includes the run, repository, HEAD, target ref and SHA, candidate, diff digest and policy. A consumed ID cannot be reused. An interrupted approval before promotion requires a new checkpoint. The general handoff command cannot authorize a checkpoint.

**TTY confirmation provides friction only.** An agent running as the operator could simulate a terminal or modify same-user state. OS-level separation requires `OsUserBackend` with a separate, low-privilege agent identity, operator-only ledger and credentials, and restricted access to the supervisor and its terminal. The prompt supplies no cryptographic identity proof.

## Promotion recovery

The runner journals old and new refs and a promotion ownership ref before the Git transaction. Recovery compares live refs with the recorded intent. A failed deployment check starts reverse-order compensation. Each restored operation adds a `compensation_executed` audit event. A crash after a ref was restored can be resumed without applying that CAS twice. Divergence, lost ownership and irreversible operations require operator review. Deployment checks must be safe to repeat. Git compensation cannot undo an external deployment.

## Audit and recovery

Keep the ledger, HMAC key and anchor outside stage worktrees. Supply `--audit-hmac-key-file PATH` or `NA_AUDIT_HMAC_KEY_FILE` and `--audit-anchor-file PATH` consistently to the runner, report commands and gate. The key is the entire raw file including newlines. Use mode 0600 and at least 32 random bytes. Short keys are rejected.

For `status`, `html` and `--inspect`, supplying either the key or the anchor triggers full event-chain verification for the selected run, even if only recent events are displayed. The key file flag takes precedence over the environment. A signed run needs its key. An anchor alone checks an unsigned chain against that external record. A key alone authenticates the signed chain without checking the external record. Pass both for both checks.

```sh
export NA_AUDIT_HMAC_KEY_FILE="$KEY"
python3 -B scripts/workflow_report.py status --state-db "$DB" --json --audit-anchor-file "$ANCHOR"
python3 -B scripts/workflow_report.py html --state-db "$DB" --out run.html --audit-anchor-file "$ANCHOR"
python3 -B scripts/workflow_runner.py --db "$DB" --inspect --audit-anchor-file "$ANCHOR"
```

Success reports `audit_status` as `verified`. A mismatch exits nonzero before writing a report. With neither input, JSON contains `"audit_status": "not_verified"`, and text, HTML command output and the HTML banner display `audit_status: not_verified`. Watch mode repeats verification on each poll. A successful workflow status such as `DONE` is independent of audit verification.

The chain and external anchor detect corruption and accidental changes. A process that can access the key and rewrite both stores can forge the history. Verification is read-only. If a crash leaves SQLite one event ahead, resume validates the chain and repairs the exact prefix before continuing. For explicit recovery run

```sh
python3 -B scripts/workflow_report.py repair-anchor --state-db "$DB" --run-id "$RUN" \
  --audit-anchor-file "$ANCHOR" --audit-hmac-key-file "$KEY"
```

Omit the key argument for unsigned runs. An absent entry is recoverable only for an empty unsigned run or one valid genesis event. Investigate any other mismatch before restoring a trusted database and anchor pair.

## Verification and packaging

Run the following as a non-root user. The gate checks the core alone when there is no sibling `tool-library` and reports `"tool_library_status": "not_present_skipped"`. An adjacent library is checked automatically. A missing or malformed explicitly selected installation fails the check.

```sh
python3 -B -m unittest discover -s tests
python3 -B scripts/verify_workflow_gate.py --self-test
python3 -B evals/runner_smoke.py
python3 scripts/bench_lifecycle.py --smoke --json

# Optional companion checkout
TOOLS="$HOME/neon-tools/tool-library"
python3 -B scripts/verify_workflow_gate.py --self-test --core-root "$PWD" --tool-library-root "$TOOLS"
python3 -B -m unittest discover -s "$TOOLS/tests"
```

The default Promptfoo configuration uses the offline Python runner provider. The seven prompt and rubric cases are in `evals/promptfoo.semantic.yaml`. Select the model provider explicitly when running those cases.

The release packager requires clean Git checkouts for both projects. It archives tracked files from both commits, omits bytecode and verifies every extracted payload file. The default production bundle retains design history. The OSS bundle excludes `docs/history/` and requires the public project files and both MIT licenses. The packager looks for an adjacent tool library first, then `~/neon-tools/tool-library`. Run from the core checkout.

```sh
python3 -B scripts/package_release.py       # /tmp/neon-astra-dev-team-v5.1.1-prod-bundle.zip
python3 -B scripts/package_release.py --oss
BUNDLE=/tmp/neon-astra-dev-team-v5.1.1-oss.zip
VERIFY=$(mktemp -d)
unzip -q "$BUNDLE" -d "$VERIFY"
(cd "$VERIFY" && sha256sum -c SHA256SUMS)
```

`BUILD_METADATA.json` records both commits, runtime requirements and the UTC build time. `SHA256SUMS` covers the metadata and both source trees, excluding the checksum file itself. This checks **integrity**. Anyone who replaces the archive can also replace its checksums. To verify **authenticity**, compare the archive digest with a trusted independently published digest or verify a trusted signature.

## License and trademarks

Distributed under the [MIT License](https://github.com/Califormer/neon-astra-dev-team/blob/main/LICENSE). See [contributing](https://github.com/Califormer/neon-astra-dev-team/blob/main/CONTRIBUTING.md), [security reporting](https://github.com/Califormer/neon-astra-dev-team/blob/main/SECURITY.md) and the [changelog](https://github.com/Califormer/neon-astra-dev-team/blob/main/CHANGELOG.md). Third-party product names and trademarks belong to their respective owners. References to providers and tools imply no affiliation or endorsement.
