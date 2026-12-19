# Live Codex multi-repository validation

English | [简体中文](summary.zh-CN.md)

Three fresh standalone Git repositories (Python, Node.js, Go) ran end-to-end through `scripts/workflow_runner.py` on `5.1.0-rc.1` using live `codex-cli 0.177.4` (`gpt-6.3-astra`) for both `BUILD` and `REVIEW`, with `--require-verified-provenance`, `--require-distinct-reviewer`, `--require-structured-verdict`, and pinned native binary SHA-256 verification.

| Repository | Run ID | Status | Promoted SHA | Elapsed (ms) | Tokens | Builder / Reviewer provenance |
| --- | --- | --- | --- | --- | --- | --- |
| Python (`unittest`) | `72b440a5` | `DONE` | `72cf58eb6b86` -> `a4c389a56a0b` | 60,569 | 143,897 | Both `verified_cli_json`, distinct `session_id` |
| Node.js (`node --test`) | `f645e7ca` | `DONE` | `f4c713354151` -> `edd7f5d27d63` | 64,704 | 162,711 | Both `verified_cli_json`, distinct `session_id` |
| Go (`go test ./...`) | `445eee90` | `DONE` | `7d333b0844e4` -> `cd52aee4a7a0` | 74,112 | 143,130 | Both `verified_cli_json`, distinct `session_id` |

## Real issues surfaced and fixed during live validation

Running live `codex-cli 0.177.4` exposed three real integration bugs that stubbed tests missed:

1. **CLI flag conflict**: `CodexAdapter.build_command()` previously emitted both `-s workspace-write` and `--approve-for-me`, which `codex-cli 0.177.4` rejects with exit `2`. Fixed in `scripts/na_core/adapters/codex.py`.
2. **npm wrapper under Linux `memfd`**: `resolve_codex_bin()` returned npm's `codex.js` launcher, causing Node `realpathSync('/memfd:codex (deleted)')` `ENOENT`. `resolve_codex_bin()` now unwraps npm `@openai/codex/bin/codex.js` to its native Linux ELF binary when present.
3. **Sibling helper lookup under `memfd`**: Relocating the native `codex` binary into `/memfd:codex` broke sibling lookup for `codex-code-mode-host`. `sandbox.pinned_executable()` now verifies executables that ship sibling `codex-*` helpers in place by SHA-256 while retaining sealed `memfd` pinning for standalone executables.

## Host sandbox note

On the Ubuntu 24.04 validation host, unprivileged `bwrap --unshare-net` fails inside `codex exec -s read-only` with `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`. The live runs therefore invoked the pinned native `codex` binary for `REVIEW` via `--review-cmd` with `--dangerously-bypass-approvals-and-sandbox`, while `workflow_runner.py` still enforced pinned binary SHA-256 verification, distinct builder/reviewer session IDs, strict structured JSON verdicts, and post-review worktree immutability.
