# 验证环境

[English](environment.md) | 简体中文

工作流版本 `5.1.1-rc.2`，Schema `5.0`。当前正式支持的适配器为 **Shell** 与 **Codex CLI**；Claude Code 与 Gemini CLI 标注为**实验性（仅夹具验证，无真实联调）**。

| 运行时 | 实测版本 |
| --- | --- |
| 系统 / 内核 | Ubuntu 24.04，Linux `6.8.0-138-generic`（`x86_64`） |
| LSM / Landlock | `lockdown,capability,landlock,yama,apparmor`（Landlock ABI v4） |
| 用户命名空间 | `kernel.apparmor_restrict_unprivileged_userns = 1`（拦截非特权 `bwrap` UID 映射） |
| Python | 3.12.3 |
| SQLite | 3.45.1 |
| Git | 2.43.0 |
| Node.js | 24.22.1 |
| npm | 12.2.3 |
| Go | 1.27.5 `linux/amd64` |
| GCC | 13.3.0 |
| Codex CLI | `0.177.4`（`gpt-6.3-astra`） |

- **确定性 Shell 基线**（`python3 tests/validate_phase4.py`）：在本地以同一系统身份和宿主机网络运行，不需要任何模型账号或在线推理。
- **真实 Codex 实测**（`codex-live-multi-repo/`、`ai-review-real-bug/`、`ai-review-benchmark/`）：需要已登录的 Codex CLI 账号与在线 `gpt-6.3-astra` 推理。该宿主机上 Bubblewrap 与 Docker 探测均返回 `WARN`，因此 REVIEW 在 `landlock_partial`（5.1.0-rc.1 旧记录为 `none`）下运行，并在结束后校验工作树与 Git 元数据；每条 REVIEW 审计记录都会独立写入 `runner_isolation` 和 `codex_sandbox_bypass`。
