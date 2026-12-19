# Validation environment

English | [简体中文](environment.zh-CN.md)

Workflow `5.1.1-rc.2`, schema `5.0`. Officially supported adapters: **Shell** and **Codex CLI**. Claude Code and Gemini CLI remain **Experimental (fixture-only, unverified live)**.

| Runtime | Observed version |
| --- | --- |
| OS / Kernel | Ubuntu 24.04, Linux `6.8.0-138-generic` (`x86_64`) |
| LSM / Landlock | `lockdown,capability,landlock,yama,apparmor` (Landlock ABI v4) |
| User namespaces | `kernel.apparmor_restrict_unprivileged_userns = 1` (blocks unprivileged `bwrap` uid map) |
| Python | 3.12.3 |
| SQLite | 3.45.1 |
| Git | 2.43.0 |
| Node.js | 24.22.1 |
| npm | 12.2.3 |
| Go | 1.27.5 `linux/amd64` |
| GCC | 13.3.0 |
| Codex CLI | `0.177.4` (`gpt-6.3-astra`) |

- **Deterministic Shell baseline** (`python3 tests/validate_phase4.py`): ran locally with the same OS identity and host networking. No provider account or hosted inference was required.
- **Live Codex runs** (`codex-live-multi-repo/`, `ai-review-real-bug/`, `ai-review-benchmark/`): required an authenticated Codex CLI account and hosted `gpt-6.3-astra` inference. Because Bubblewrap and Docker probes both returned `WARN` on this host, REVIEW ran under `landlock_partial` (or `none` on prior 5.1.0-rc.1 runs) with post-run worktree/Git metadata checks; each REVIEW audit entry records `runner_isolation` and `codex_sandbox_bypass` independently.
