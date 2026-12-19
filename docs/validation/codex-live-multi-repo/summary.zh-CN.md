# 真实 Codex 多仓库端到端验证

[English](summary.md) | 简体中文

以下三组验证均在全新的独立 Git 仓库（Python、Node.js、Go）中，使用 `5.1.1-rc.2` 默认配置通过 `scripts/workflow_runner.py` 调用真实 `codex-cli 0.177.4`（`gpt-6.3-astra`，`--codex-tier medium`）的 `--codex-dev-prompt` 与 `--codex-review-prompt` 跑完全流程。全程开启 `--require-verified-provenance`、`--require-distinct-reviewer`、默认严格结构化 JSON 裁决以及原生 ELF 二进制 SHA-256 校验，`BUILD` 和 `REVIEW` 均未传入任何绕过沙箱的参数。

| 仓库类型 | 运行 ID | 状态 | 晋升前后 SHA | 耗时 (ms) | Tokens | REVIEW 隔离与绕过状态 | 裁决存档 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Python (`unittest`) | `76933ab3` | `DONE` | `637b7ab8a5f5` -> `eb759fd0f513` | 101,754 | 132,822 | `landlock_partial`，`codex_sandbox_bypass: false` | `review-verdict-76933ab3.json` (`PASS`) |
| Node.js (`node --test`) | `78e9dc41` | `DONE` | `09a318876a0e` -> `0baa171ff88f` | 105,512 | 133,404 | `landlock_partial`，`codex_sandbox_bypass: false` | `review-verdict-78e9dc41.json` (`PASS`) |
| Go (`go test ./...`) | `cc274bb4` | `DONE` | `97be36aa7468` -> `0ccb39ef7000` | 115,570 | 180,054 | `landlock_partial`，`codex_sandbox_bypass: false` | `review-verdict-cc274bb4.json` (`PASS`) |

三组运行中 `BUILD:default` 与 `REVIEW` 均为 `verified_cli_json`，`session_id` 互异，且原生二进制 SHA-256（`3a06dba71debee8e...`）一致；每轮结构化 JSON 裁决均保存在候选工作树之外的 `.neon-astra/review-verdict-<run_id>.json`。

## 宿主机沙箱说明与 `5.1.1-rc.2` 内联 diff 投影

在开启 `kernel.apparmor_restrict_unprivileged_userns=1` 的 Ubuntu 24.04 主机上，`codex exec -s read-only` 无法通过非特权 `bwrap --unshare-net` 执行外部 Shell 命令（报 `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`）。`5.1.1-rc.2` 在 `stage_attempt.py` 中为 `--codex-review-prompt` 自动附加有界候选 `git diff`（上限 24 KiB，包裹在 `<untrusted-data-...>` 内，当提示词尚未自带 diff 时触发）。评审端可直接读取 diff 并在 Linux Landlock（`landlock_partial`）下以 `codex_sandbox_bypass = false` 完成只读裁决，同时保留评审后工作树元数据核验，不再需要 `5.1.0` 时期的 `--dangerously-bypass-approvals-and-sandbox` 变通写法。

## 实测暴露并修复的 4 个真实问题（`5.1.0` -> `5.1.1-rc.2`）

1. **参数冲突**：`CodexAdapter.build_command()` 此前同时传了 `-s workspace-write` 和 `--approve-for-me`，`codex-cli 0.177.4` 会直接报退出码 `2`。已在 `scripts/na_core/adapters/codex.py` 修正。
2. **npm 包装脚本与 Linux `memfd` 不兼容**：`resolve_codex_bin()` 现已在 Linux 上自动解析到同目录下的原生 ELF 二进制。
3. **`memfd` 破坏同目录辅助进程查找**：`sandbox.pinned_executable()` 对带 `codex-*` 辅助程序的二进制改为原地 SHA-256 校验，无辅助程序的独立可执行文件继续走密封 `memfd`。
4. **只读 REVIEW 去除沙箱绕过**：`scripts/na_core/stage_attempt.py` 内联投影候选 diff，使 `codex exec -s read-only` 无需触发 `bwrap` 或传入 `--dangerously-bypass-approvals-and-sandbox` 即可直接评审改动。
