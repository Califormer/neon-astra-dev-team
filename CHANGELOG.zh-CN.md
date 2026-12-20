# 更新日志

[English](CHANGELOG.md) | 简体中文

## 5.1.2 正式版 · 2026-12-20

- **12 条被拦干净样本可执行 PoC 裁决**：`evals/ai_review_benchmark/adjudicate_clean_12.py` 输出机器可读结果 `docs/validation/ai-review-benchmark/poc-adjudication.json`——**确认真问题 12/30**（6 条含 `high`，6 条仅 `medium`）、**不可复现 0/30**、**真误报 0/30（95% Wilson CI [0.0%, 11.4%]）**。
- **新增 `--review-block-severity {any,low,medium,high}` 严重度阈值策略与审计留痕**：默认 `any`（未知/缺失严重度、空 `findings` 及 `REJECTED`/`FAIL` 一律失败关闭）。低级别 `BLOCKED` 被策略放行为 `PASS` 时，原始判决与完整被放行发现同时保留在 `.neon-astra/review-verdict-<run_id>.json`（`policy_override`）与 SQLite `REVIEW` `STEP_END` 审计事件（`review_policy_override: true`），续跑锁定不可漂移。
- **`cand-17`～`cand-20` 干净重跑（正式澄清目录竞态）**：使用独立 `tempfile.mkdtemp()` 目录重跑结果 **4/4 `main_unchanged=true`**、**0/4 `promoted=true`**、**4/4 判决文件落盘**、**0 协议错误**，证实原 `cand-18` 的 `promoted=true` 仅系旧 harness 目录竞态。
- **Holdout 独立验证集（6 组 / 12 样本）`any` vs `high` 对比实测**：新增与 P1–P30 完全不重叠的 `evals/ai_review_benchmark/holdout_pairs.py`。真实 `gpt-6.3-astra`（`medium`）实测：`any` 拦截 **6/6 缺陷（TPR 100.0%，95% CI [60.97%, 100.0%]）**、放行 **1/6 干净对照**（0 策略放行）；`high` 保持 **6/6 缺陷拦截（TPR 100.0%）**，干净对照放行升至 **4/6（TNR 66.7%，95% CI [30.0%, 90.32%]）**，并验证 **2 条 `review_policy_override: true` 审计记录**（`holdout-11`、`holdout-12`，0 协议错误）。
- **`workflow_report.py status --json` 暴露 `promoted_sha` 字段**：修复 Holdout 核验中发现的可观测性缺口，与 `run_bench_60.py` 对账口径对齐。

## 5.1.1 正式版 · 2026-12-19

- **修复 PyPI wheel 目录布局下的 `complexity.py` 缺陷**：在独立第二宿主机洁净实装验收中捕获——`neon-astra-gate --self-test` 现同时兼容源码目录 `scripts/` 与 wheel 安装目录 `neon_astra/_scripts/`，并统一归一化复杂度基线键名，已在 `tests/test_package_release.py` 补齐回归单测。
- **补充独立第二宿主机洁净环境（PyPI + Bubblewrap）验证**：在另一台具备可用非特权 Bubblewrap 的 Ubuntu 24.04.2 LTS 宿主机上，无本地源码直接从公网 PyPI 安装并验证 `neon-astra --doctor --json`（`bubblewrap: PASS`）以及 `--require-sandbox --require-review-isolation` 下的 `PASS` 晋升与 `BLOCKED` 拦截（详见 [second-host-verification/summary.zh-CN.md](docs/validation/second-host-verification/summary.zh-CN.md)）。
- **摘除 RC，晋升为 `5.1.1` 正式版**：合并 `5.1.1-rc.1` 与 `5.1.1-rc.2` 全部加固项（默认强制结构化 JSON 评审裁决、`shlex` 参数级绕过检测、全量留存 `.neon-astra/review-verdict-<run_id>.json`、Linux Landlock 防写边界明示、Codex 非致命流事件修复、多仓库真机复测与 30 组 60 样本盲测基准）。正式支持适配器仍为 **Shell** 与 **Codex CLI**；Claude Code 与 Gemini CLI 维持**实验性（仅夹具）**。

## 5.1.1-rc.2 候选版 · 2026-12-19

- **绕过检测升级与评审原始结论留存**：`detect_codex_sandbox_bypass()` 从字符串匹配升级为 `shlex.split` 参数解析，覆盖 `--dangerously-bypass-approvals-and-sandbox`、`--yolo`、`-s`/`--sandbox=danger-full-access` 及 `-c`/`--config sandbox_mode=danger-full-access`。每次 REVIEW 的完整结构化 JSON 裁决（`verdict`、`reason_codes`、`findings`、`summary`）现在会写入 `.neon-astra/review-verdict-<run_id>.json`，并在审计日志中记录文件名。
- **内联 diff 投影与 Landlock 边界明示**：`--codex-review-prompt` 未自带 diff 时自动附带受限大小的候选 `git diff`（包裹在 `<untrusted-data-...>` 内），在无 `bwrap` 的 Linux 上无需绕过沙箱即可只读评审；在 `SECURITY.zh-CN.md` 中明确写清 Linux Landlock **仅限制文件系统写入，不限制读取与网络**。
- **修复 Codex 非致命提示事件误杀 `PASS` 的真实 bug**：在 60 样本基准测试中捕获——`codex-cli 0.177.4` 正常完成前发出的非致命 `{"type":"error"}` 提示（`Reconnecting...`、`Falling back from WebSockets to HTTPS transport.`、后台 `Codex could not update marketplace ...` 超时）不再覆盖已完成的合法 `PASS` 裁决，真实错误与 `turn.failed` 仍失败关闭。
- **刷新 `5.1.1-rc.2` 真实多仓库与 30 组（60 样本）盲测基准**：在 `5.1.1-rc.2` 默认配置与零绕过条件下重跑 Python（`76933ab3`）、Node.js（`78e9dc41`）、Go（`cc274bb4`）真实 Codex 端到端验证及 `validate_phase4.py`（12/12）；将[盲测注入缺陷基准](docs/validation/ai-review-benchmark/summary.zh-CN.md)扩至 **30 组（60 样本）**并全量归档原始 [findings.json](docs/validation/ai-review-benchmark/findings.json)：**缺陷拦截 30/30（TPR 100.0%，95% CI [88.6%, 100.0%]）**、**根因命中 30/30**、**干净对照拦截 12/30（FPR 40.0%，95% CI [24.6%, 57.7%]；其中 6 条为参考代码真实高危边界问题，6 条为中危严格校验）**、**协议失败 0/60**。

## 5.1.1-rc.1 候选版 · 2026-12-19

- **破坏性变更（默认策略收紧）**：新运行默认强制要求 4 字段结构化 JSON 评审结论（`require_structured_verdict = true`）。旧版纯文本 Shell 评审器需显式传 `--no-require-structured-verdict`（或已弃用别名 `--allow-legacy-verdict`，或在 TOML 中设 `require_structured_verdict = false`；legacy 正则路径计划在 `v6.0.0` 移除）。旧账本缺少该字段或为 `false` 时续跑继续保持兼容，不静默回填，且拒绝冲突覆盖。
- **REVIEW 隔离分级与双维度遥测**：新增 `--require-review-isolation`（仅允许 Bubblewrap 或 Docker 只读快照执行 Shell REVIEW，不可用时直接失败退出）；在支持的 Linux 宿主机上为本机/推理 REVIEW 启用 Landlock ABI >= 3 部分防写加固（`landlock_partial`）并保留已认证 `CODEX_HOME`；新增运行后工作树与 Git 元数据快照校验（`st_mode`、`st_size`、`st_ino`、`st_mtime_ns`、`st_ctime_ns`、`.git/HEAD` 及 refs），检测到篡改即记为 `REVIEW_MUTATED_CANDIDATE`。审计日志独立记录 `runner_isolation` 与 `codex_sandbox_bypass`。
- **适配器范围诚实化与文档校准**：明确正式支持范围为 **Shell** 与 **Codex CLI**，在 README、SKILL.md、CHANGELOG 和兼容性矩阵中将 Claude Code 与 Gemini CLI 标注为**实验性（仅夹具，无真实联调）**；将 `pyproject.toml` 描述改为 `optional HMAC-chained audit logs`；更新 `docs/validation/environment.zh-CN.md` 到 `5.1.1-rc.1` 并区分确定性 Shell 基线（无需账号）与真实 Codex 实测。
- **盲测注入缺陷 AI 评审试点**：新增 [6 组（12 样本）盲测试点报告](docs/validation/ai-review-benchmark/summary.zh-CN.md)（真实 `codex-cli 0.177.4` / `gpt-6.3-astra`，全程 `landlock_partial` 且 `codex_sandbox_bypass = false`）：**缺陷拦截 6/6（TPR 100.0%，95% CI [61.0%, 100.0%]）**，**干净对照误拦 2/6（FPR 33.3%，95% CI [9.7%, 70.0%]）**，**协议解析失败 0/12**。

## 5.1.0-rc.1 候选版 · 2026-12-19

- 评审默认请求 JSON 结论。可用 `--require-structured-verdict` 强制执行，续跑时沿用原设置。拆分运行初始化、工作流状态、阶段执行和回滚逻辑。
- 在 Schema 5.0 下冻结 v5 CLI、TOML 与 formula 契约。可通过 `--builder-adapter` 和 `--reviewer-adapter`（或对应的下划线配置键）分别指定构建与评审适配器，旧版命令和兜底链继续兼容。
- 新增实验性（仅夹具测试，无真实联调）的 Claude Code 最终结果解析和 Gemini CLI 无交互响应解析。两者在字段存在时记录未验证身份；Shell 标记继续按自报处理；只有固定了可执行文件指纹（pin）的直接 Codex 会话才算已验证可信。
- 续跑时绑定显式适配器配置，需保持原有 formula 和命令。待收尾的回滚在不依赖验证沙箱后端时也能恢复归属目标；若目标分支被外部并发改动，则停下来交给操作者处理。
- 修复真实运行 `codex-cli 0.177.4` 暴露的 3 个集成问题：消除 `-s workspace-write` 与 `--approve-for-me` 参数冲突、Linux 上将 npm `codex.js` 解析为原生 ELF 二进制，以及对含 `codex-*` 辅助程序的二进制改用原地 SHA-256 校验（避免 `/memfd` 导致辅助程序找不到）。
- 新增面向 PyPI 的 `neon_astra` 命名空间打包与命令行入口（`neon-astra`、`neon-astra-report`、`neon-astra-gate`、`neon-astra-mount`），并添加 `.github/workflows/publish.yml`（OIDC Trusted Publishing）。
- 发布[验证记录](docs/validation/README.zh-CN.md)，包含 [Codex 真实多仓库实测](docs/validation/codex-live-multi-repo/summary.zh-CN.md)（Python / Node.js / Go）、[单样本注入退款缺陷门禁验证](docs/validation/ai-review-real-bug/summary.zh-CN.md)及中断回滚演练。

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
