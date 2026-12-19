# CLI 兼容性矩阵

[English](compatibility-matrix.md) | 简体中文

| 适配器 | 宿主机实测证据 | 模型协议证据 | 最高可信等级 |
| --- | --- | --- | --- |
| Shell | 三个独立仓库 LIVE 实跑 | LIVE 确定性构建与评审命令 | 自报或无 |
| Codex CLI 0.177.4 | LIVE 版本与 `exec --help` 核验 | SYNTHETIC/FIXTURE JSONL，无在线推理 | 固定直接可执行文件 + 有效会话时为已验证（verified） |
| Claude Code 2.1.332 | 仅 LIVE 版本与帮助核验 | SYNTHETIC/FIXTURE print 与 stream 结果，无认证在线推理 | 未验证 CLI 标记 |
| Gemini CLI | UNAVAILABLE（本机未安装） | SYNTHETIC/FIXTURE headless JSON 与增量流 | 未验证 init 标记或无 |

夹具流水线用临时可执行文件把 Claude 构建器和 Gemini 评审器的输出送进核心层，校验用量、预算、身份、工具输出与 stderr 隔离，以及 `verified-only` 策略下的拒批逻辑。提供商可能省略模型、会话或费用字段；核心层不会从工具输出或提示词文本里反推缺失的身份。
