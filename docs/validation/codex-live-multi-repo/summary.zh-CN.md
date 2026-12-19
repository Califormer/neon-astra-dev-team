# 真实 Codex 多仓库端到端验证

[English](summary.md) | 简体中文

以下三组验证均在全新的独立 Git 仓库（Python、Node.js、Go）中，通过 `scripts/workflow_runner.py`（`5.1.0-rc.1`）调用真实 `codex-cli 0.177.4`（`gpt-6.3-astra`）跑完 `BUILD`、`TEST`、`REVIEW` 到 CAS 晋升全流程，并开启 `--require-verified-provenance`、`--require-distinct-reviewer`、`--require-structured-verdict` 以及原生二进制 SHA-256 校验。

| 仓库类型 | 运行 ID | 状态 | 晋升前后 SHA | 耗时 (ms) | Tokens | 构建 / 评审来源证明 |
| --- | --- | --- | --- | --- | --- | --- |
| Python (`unittest`) | `72b440a5` | `DONE` | `72cf58eb6b86` -> `a4c389a56a0b` | 60,569 | 143,897 | 均为 `verified_cli_json`，`session_id` 互异 |
| Node.js (`node --test`) | `f645e7ca` | `DONE` | `f4c713354151` -> `edd7f5d27d63` | 64,704 | 162,711 | 均为 `verified_cli_json`，`session_id` 互异 |
| Go (`go test ./...`) | `445eee90` | `DONE` | `7d333b0844e4` -> `cd52aee4a7a0` | 74,112 | 143,130 | 均为 `verified_cli_json`，`session_id` 互异 |

## 实测暴露并修复的 3 个真实问题

用真实 `codex-cli 0.177.4` 跑完流程时，暴露了三个桩测试没有覆盖到的集成缺陷，现已修复：

1. **参数冲突**：`CodexAdapter.build_command()` 此前同时传了 `-s workspace-write` 和 `--approve-for-me`，`codex-cli 0.177.4` 会直接报退出码 `2`。已在 `scripts/na_core/adapters/codex.py` 修正。
2. **npm 包装脚本与 Linux `memfd` 不兼容**：`resolve_codex_bin()` 此前返回 npm 的 `codex.js` 入口，复制到 `memfd` 后 Node 调用 `realpathSync('/memfd:codex (deleted)')` 报 `ENOENT`。现已在 Linux 上自动解析到同目录下的原生 ELF 二进制。
3. **`memfd` 破坏同目录辅助进程查找**：把原生 `codex` 复制到 `/memfd:codex` 会导致其找不到同目录的 `codex-code-mode-host`。`sandbox.pinned_executable()` 现对带 `codex-*` 辅助程序的二进制改为原地 SHA-256 校验，无辅助程序的独立可执行文件继续走密封 `memfd`。

## 宿主机沙箱说明

在本次验证使用的 Ubuntu 24.04 主机上，`codex exec -s read-only` 内部的非特权 `bwrap --unshare-net` 会因内核/AppArmor 限制报 `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`。因此本次真实运行的 `REVIEW` 阶段通过 `--review-cmd` 直接调用已固定 SHA-256 的原生 `codex`（带 `--dangerously-bypass-approvals-and-sandbox`），同时 `workflow_runner.py` 仍强制执行二进制哈希校验、构建/评审独立会话校验、结构化 JSON 裁决以及评审后工作树不可变检查。
