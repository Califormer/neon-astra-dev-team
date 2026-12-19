# Live Codex multi-repository validation

English | [简体中文](summary.zh-CN.md)

Three fresh standalone Git repositories (Python, Node.js, Go) ran end-to-end through `scripts/workflow_runner.py` on `5.1.1-rc.2` defaults using live `codex-cli 0.177.4` (`gpt-6.3-astra`, `--codex-tier medium`) via `--codex-dev-prompt` and `--codex-review-prompt`, with `--require-verified-provenance`, `--require-distinct-reviewer`, default strict structured JSON verdicts, pinned native ELF binary SHA-256 verification, and zero sandbox-bypass flags on `BUILD` or `REVIEW`.

| Repository | Run ID | Status | Promoted SHA | Elapsed (ms) | Tokens | REVIEW isolation & bypass | Verdict artifact |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Python (`unittest`) | `76933ab3` | `DONE` | `637b7ab8a5f5` -> `eb759fd0f513` | 101,754 | 132,822 | `landlock_partial`, `codex_sandbox_bypass: false` | `review-verdict-76933ab3.json` (`PASS`) |
| Node.js (`node --test`) | `78e9dc41` | `DONE` | `09a318876a0e` -> `0baa171ff88f` | 105,512 | 133,404 | `landlock_partial`, `codex_sandbox_bypass: false` | `review-verdict-78e9dc41.json` (`PASS`) |
| Go (`go test ./...`) | `cc274bb4` | `DONE` | `97be36aa7468` -> `0ccb39ef7000` | 115,570 | 180,054 | `landlock_partial`, `codex_sandbox_bypass: false` | `review-verdict-cc274bb4.json` (`PASS`) |

All three runs verified both `BUILD:default` and `REVIEW` as `verified_cli_json` with distinct `session_id` values and identical pinned native binary SHA-256 (`3a06dba71debee8e...`), and persisted full structured JSON verdicts outside the candidate worktree under `.neon-astra/review-verdict-<run_id>.json`.

## Host sandbox note and `5.1.1-rc.2` inline diff projection

On Ubuntu 24.04 hosts with `kernel.apparmor_restrict_unprivileged_userns=1`, `codex exec -s read-only` cannot spawn unprivileged `bwrap --unshare-net` for shell commands (`bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`). In `5.1.1-rc.2`, `stage_attempt.py` automatically appends the bounded candidate `git diff` (up to 24 KiB, wrapped in `<untrusted-data-...>`) to `--codex-review-prompt` when no inline diff is already present. This lets `REVIEW` run `codex exec -s read-only` under Linux Landlock (`landlock_partial`) with `codex_sandbox_bypass = false` and post-run worktree metadata checks, eliminating the earlier `5.1.0` workaround that passed `--dangerously-bypass-approvals-and-sandbox`.

## Real issues surfaced and fixed during live validation (`5.1.0` -> `5.1.1-rc.2`)

1. **CLI flag conflict**: `CodexAdapter.build_command()` previously emitted both `-s workspace-write` and `--approve-for-me`, which `codex-cli 0.177.4` rejects with exit `2`. Fixed in `scripts/na_core/adapters/codex.py`.
2. **npm wrapper under Linux `memfd`**: `resolve_codex_bin()` now unwraps npm `@openai/codex/bin/codex.js` to its native Linux ELF binary when present.
3. **Sibling helper lookup under `memfd`**: `sandbox.pinned_executable()` verifies executables that ship sibling `codex-*` helpers in place by SHA-256 while retaining sealed `memfd` pinning for standalone executables.
4. **Read-only REVIEW without sandbox bypass**: Bounded candidate diff projection in `scripts/na_core/stage_attempt.py` lets `codex exec -s read-only` inspect changes directly without invoking `bwrap` or `--dangerously-bypass-approvals-and-sandbox`.
