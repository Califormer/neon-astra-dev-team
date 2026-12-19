# 更新日志

[English](CHANGELOG.md) | 简体中文

## 5.1.0-rc.1 候选版 · 2026-12-19

- 评审默认请求 JSON 结论。可用 `--require-structured-verdict` 强制执行，续跑时沿用原设置。拆分运行初始化、工作流状态、阶段执行和回滚逻辑。
- 在 Schema 5.0 下冻结 v5 CLI、TOML 与 formula 契约。可通过 `--builder-adapter` 和 `--reviewer-adapter`（或对应的下划线配置键）分别指定构建与评审适配器，旧版命令和兜底链继续兼容。
- 新增 Claude Code 最终结果解析和 Gemini CLI 无交互（headless）响应解析。两者在字段存在时记录未验证身份；Shell 标记继续按自报处理；只有固定了可执行文件指纹（pin）的直接 Codex 会话才算已验证可信。
- 续跑时绑定显式适配器配置，需保持原有 formula 和命令。待收尾的回滚在不依赖验证沙箱后端时也能恢复归属目标；若目标分支被外部并发改动，则停下来交给操作者处理。
- 修复真实运行 `codex-cli 0.177.4` 暴露的 3 个集成问题：消除 `-s workspace-write` 与 `--approve-for-me` 参数冲突、Linux 上将 npm `codex.js` 解析为原生 ELF 二进制，以及对含 `codex-*` 辅助程序的二进制改用原地 SHA-256 校验（避免 `/memfd` 导致辅助程序找不到）。
- 新增面向 PyPI 的 `neon_astra` 命名空间打包与命令行入口（`neon-astra`、`neon-astra-report`、`neon-astra-gate`、`neon-astra-mount`），并添加 `.github/workflows/publish.yml`（OIDC Trusted Publishing）。
- 发布[验证记录](docs/validation/README.zh-CN.md)，包含 [Codex 真实多仓库实测](docs/validation/codex-live-multi-repo/summary.zh-CN.md)（Python / Node.js / Go）、[真实 AI 评审拦截 3 个退款缺陷案例](docs/validation/ai-review-real-bug/summary.zh-CN.md)及中断回滚演练。

## 5.0.5-rc · 2026-12-19

- 将运行器自检、模块校验、账本加载和 Git 引用切换拆成辅助函数，四个热点函数全部压到 100 行以内，移出复杂度基线豁免。
- 抽离 Shell 与 Codex 的命令规划、事件解码、用量与来源证据；核心层继续掌握执行与晋升策略。原有 CLI 参数、兜底指纹和 Schema 5.0 检查点保持兼容。
- 限制 Codex 评审批准只能来自 stdout 上最后一条完整的助手回复；工具事件、带日志前缀的 JSON 和 stderr 都不能放行。

## 5.0.4-rc · 2026-12-19

- 新增 `workflow_runner.py init` 生成显式 TOML 起步配置，新增 `--doctor --json` 探测运行时、文件系统和沙箱能力。
- 新增网络文件系统拒绝检查，并支持记录在策略里的 `--allow-network-fs` 覆盖项。账本 Schema 保持 `5.0`。
- 新增 `--sandbox-backend auto`、仅覆盖验证阶段的 `--require-sandbox`、分层 `sandbox_posture`，以及续跑策略固定检查与回滚恢复。
- 新增 `workflow_report.py backup`，支持在线 WAL 快照、加锁协同导出外部 anchor、强制完整性和审计链校验，以及单文件原子落盘。

## 5.0.3-rc · 2026-12-19

- 新增由运行器生成的 LINT、TEST、QA 验证回执，以及确定性 Git diff 评审参考脚本。
- 新增临时仓库晋升演示、生命周期基准测试、Linux 覆盖率统计和适配器特征测试。
- 补齐中英文文档里关于 Jev 数据外发、平台与存储限制，以及 worktree 之后晋升控制的说明。
- 无参运行 `verify_workflow_gate.py` 现在直接跑自测。账本 Schema 保持 `5.0`。

## 5.0.2-rc · 2026-12-18

- 声明 setuptools 构建后端，并将 MIT 许可证元数据兼容到 setuptools 68 及 77+；补齐直接从源码目录运行 skill 的说明。
- Git 测试改为先探测宿主机是否生效仓库配置和引用事务钩子，再决定是否依赖它们。
- 扩展外发脱敏规则，覆盖独立 64 位十六进制串以及引号或赋值语句里的长数字串。
- 在补齐多仓库真实 Codex + Gemini 联调记录前维持 RC 标记。

## 5.0.1-rc · 2026-12-18

- 独立门禁会检查核心源码，并在缺少可选工具库时如实报告；显式传入的工具库路径会做校验。
- 状态查询、HTML 报告和检查命令在提供密钥或 anchor 时校验完整审计链，其他读取标注为 `not_verified`。
- 可选的 Jev 代码投影增加高熵值脱敏；受限 Git 环境允许跳过本地配置测试。
- 补充 MIT 许可、贡献指南、CI 以及生产版与开源版双打包；生产包保留设计历史，账本 Schema 保持 5.0。

## 5.0.0

- 新增有界工作流图、审批检查点和带日志的 Git 晋升恢复。
