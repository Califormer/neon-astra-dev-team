# CLI 兼容性矩阵

[English](compatibility-matrix.md) | 简体中文

| 适配器 | 支持级别 | 宿主机实测状态 | 模型协议验证方式 | 最高可信等级 |
| --- | --- | --- | --- | --- |
| Shell | **正式支持** | 真实运行（3 个独立仓库） | 真实运行（确定性构建与评审命令） | 自报来源（`self_report`）或无 |
| Codex CLI 0.177.4 | **正式支持** | 真实运行（Python / Node.js / Go 多仓库 + 盲测注入缺陷试点） | 真实 `gpt-6.3-astra` JSONL 流（已验原生二进制哈希、独立会话 ID、结构化裁决） | 经核验（需直连固定可执行文件与有效会话） |
| Claude Code | **实验性（仅夹具）** | 仅实测版本号与帮助输出（测试机未登录，`loggedIn: false`） | 合成夹具（覆盖 print 与 stream 结果，无已认证真实推理） | 未核验 CLI 标记 |
| Gemini CLI | **实验性（仅夹具）** | 不可用（测试机未安装） | 合成夹具（覆盖无头 JSON 与流式增量） | 未核验初始化标记或无 |

Codex 真实运行记录覆盖 `5.1.1-rc.2` 默认配置下 Python（`76933ab3`）、Node.js（`78e9dc41`）、Go（`cc274bb4`）三仓库端到端晋升（见 [codex-live-multi-repo/summary.zh-CN.md](codex-live-multi-repo/summary.zh-CN.md)）、单样本注入退款缺陷门禁验证（见 [ai-review-real-bug/summary.zh-CN.md](ai-review-real-bug/summary.zh-CN.md)）以及 30 组（60 样本）盲测注入缺陷基准（见 [ai-review-benchmark/summary.zh-CN.md](ai-review-benchmark/summary.zh-CN.md)）。

实验性的 Claude 与 Gemini 夹具流程使用临时可执行文件向核心注入构建器与评审器输出，检查用量、预算、身份、工具输出与 stderr 隔离，以及在仅限已核验策略下的拒绝行为。工具可省略模型、会话或费用字段，核心不会从工具输出或提示词文本中反推缺失的身份信息。
