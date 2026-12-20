# Neon + Astra Dev Team 5.1.2

[English](README.md) | 简体中文

[![CI](https://github.com/Califormer/neon-astra-dev-team/actions/workflows/ci.yml/badge.svg)](https://github.com/Califormer/neon-astra-dev-team/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/neon-astra-dev-team?color=blue)](https://pypi.org/project/neon-astra-dev-team/)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue)
[![License MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![Release 5.1.2](https://img.shields.io/badge/Release-5.1.2-blue)](CHANGELOG.zh-CN.md)

在独立的 Git worktree 中构建改动、对集成候选分支运行测试，并在本地合入前要求评审结论。SQLite 检查点支持查看进度，也能从中断处续跑。核心代码只依赖 Python 标准库，运行环境需要 POSIX、Python 3.11+、SQLite 3.35+ 和 Git。

**Neon**（架构）、**Astra**（实现）和 **Reviewer**（评审）都是可替换的角色。架构侧定方案和验收标准，实现侧提交代码改动，评审侧以只读方式检查候选分支。只要遵守[阶段契约](references/stage-contracts.zh-CN.md)，任何 CLI 或 Shell 代理都能承担这些角色。直接调用 Codex、Jev 和配套工具库都是可选项。

## 当前状态（Status）

- **`5.1.2` Stable 含义**：CLI 参数、TOML 配置、v5 formula 结构与 SQLite 账本 Schema（`5.0`）接口契约已冻结，并通过单元测试与门禁自测覆盖。
- **适配器支持范围**：正式支持并经真实运行验证的适配器为 **Shell** 与 **Codex CLI**；Claude Code 与 Gemini CLI 维持**实验性（仅夹具测试，无真实联调）**。
- **验证与采用边界**：多仓库真实 Codex 实测与 30 组（60 样本）合成基准（干净组拦截率 40%，后续将逐条 PoC 裁决；见[基准报告](docs/validation/ai-review-benchmark/summary.zh-CN.md)）均由单一维护者完成；独立第二宿主机洁净环境验证同样由同一维护者在另一台服务器上执行，目前尚无外部第三方用户的真实仓库反馈。

## 为什么选择 Neon-Astra？与同类工具对比

工作树隔离之后，谁能把哪个提交合入目标分支？Neon-Astra 对集成后的提交执行检查，要求评审明确通过。合入时用比较并交换（CAS）核对目标分支是否仍指向原提交。进程中断后，Saga 根据日志和当前引用恢复操作，必要时回滚。启用 HMAC 审计链和外部锚点后，还能核验历史记录。

| 项目 | 主要用途 |
| --- | --- |
| [Claude Squad](https://github.com/smtg-ai/claude-squad) | 在终端管理多个会话、查看改动。 |
| [Vibe Kanban](https://github.com/BloopAI/vibe-kanban) | 用看板安排任务、评审改动。 |
| [Container Use (Dagger)](https://github.com/dagger/container-use) | 在容器中运行和检查代理任务。 |
| [Agent Orchestrator (Composio)](https://github.com/ComposioHQ/agent-orchestrator) | 协调多个代理处理工单、拉取请求和 CI 反馈。 |
| [SwarmGit](https://github.com/rjben/swarm-git) | 为每个代理分配独立的分支和工作树。 |
| [VNX](https://github.com/Vinix24/vnx-orchestration) | 结合确定性检查、第二个模型的评审和人工决策，保留任务派发回执。 |

## 安装与快速上手

可直接通过 [PyPI](https://pypi.org/project/neon-astra-dev-team/) 安装 `neon-astra-dev-team`：

```sh
pip install neon-astra-dev-team
neon-astra --doctor --json
```

安装后提供四个命令行入口：`neon-astra`、`neon-astra-report`、`neon-astra-gate` 和 `neon-astra-mount`。

也可以不安装，直接以普通用户身份在源码目录或解压后的发布包根目录运行：

```sh
bash examples/quickstart_demo.sh
```

[演示脚本](examples/quickstart_demo.sh)在临时仓库中将 `greeting.txt` 合入本地 `main`，再分别尝试修改受保护路径、提交超大改动和隐藏验证回执。后三次都应输出 `BLOCKED`，脚本会逐次确认 `main` 未移动，退出时清理仓库。

[评审脚本](examples/review_gate.py)直接比较基线和候选提交，核对调度器在工作树外写入的验证回执。它不读取开发者提交的测试报告，也不在沙箱外重跑测试。默认保护 `.github/workflows/` 和 `SECURITY.md`，新增和删除合计最多 500 行，二进制改动需另行评审。可重复指定 `--protected-prefix` 替换默认列表，用 `--max-diff-lines` 调整行数限制。实际接入时请从受信任的目录调用脚本，并补充项目验收规则。

## 平台与存储限制

仅支持 POSIX 环境，Windows 用户请在 WSL2 内运行。SQLite WAL 数据库必须放在本地文件系统上，不能使用 NFS 或 SMB。默认的 `local` 后端只能减少误操作，同一用户可以改写回执，没有密码学隔离。

## 初始化与环境检查

```sh
python3 scripts/workflow_runner.py init --output neon-astra.toml
python3 scripts/workflow_runner.py --doctor --json --repo . --db .neon-astra/state.db
python3 scripts/workflow_runner.py --config neon-astra.toml --sandbox-backend auto --require-sandbox --allow-noop-stages
```

`init` 默认生成 `neon-astra.toml`，覆盖已有文件需加 `--force`。仓库配置可能包含可执行命令，审阅后须用 `--config PATH` 显式加载。优先级从低到高依次为公式默认值、指定配置和预设、命令行参数。

`--doctor` 检查 Python 3.11+、Git 工作树、SQLite WAL、Bubblewrap 命名空间执行和 Docker 守护进程。可用 `--docker-image IMAGE` 检查本地镜像。可选后端不可用时显示 WARN，FAIL 会阻止运行，UNKNOWN 表示无法识别文件系统。打开账本前会检查工作树、Git 公共目录、解析后的数据库路径和可选的 `--audit-anchor-file`。检测到网络挂载时，每次运行都需显式传入 `--allow-network-fs`。此例外会记入策略，但无法保证 WAL 和锁的可靠性。

`auto` 依次尝试 Bubblewrap、已指定本地镜像的 Docker 和本机执行。单独使用 `--require-sandbox` 会自动选择后端并禁止本机验证。Bubblewrap 和 Docker 使用只读快照隔离 TEST、QA、LINT、部署检查和 Shell REVIEW。Shell BUILD 在本机运行。示例 Git 评审脚本需要本机工作树和验证回执，离线快照不包含这些内容。查看 `policy.sandbox_posture` 可了解选择原因和各类命令的执行方式。恢复时会复查已固定的后端，不可用即停止，已开始的回滚仍可完成。

### 在线备份

```sh
python3 scripts/workflow_report.py backup --db .neon-astra/state.db --output snapshot.db --verify
```

启用 HMAC 时传入原来的 `--audit-hmac-key-file`。使用外部锚点时加 `--anchor-path PATH`，可用 `--anchor-output FILE` 指定副本路径（本例默认为 `snapshot.db.anchor.json`）。SQLite 在线备份在锚点锁保护下读取已提交的 WAL 数据。完整性和审计链检查始终执行，`--verify` 显示验证结果。每对快照请使用新路径。每个文件单独同步并原子替换，两个文件之间仍可能发生中断。请成对保存快照，禁止用旧锚点覆盖在线锚点。

## CLI 速查

在仓库根目录用 `python3 -B` 运行 `scripts/` 下的脚本，每个脚本都支持 `--help`。对 `workflow_runner.py` 来说，命令行参数会覆盖配置文件和 formula 默认值。标有 `±` 的开关同时接受反向形式，例如 `--no-sync-main`。

| 参数分组 | 选项 |
| --- | --- |
| 配置 | `--formula`、`--config`、`--preset`、`--mode`、`--query` |
| 仓库与状态 | `--repo`、`--base-branch`、± `--sync-main`、`--db`、`--resume ID`、`--inspect [ID]`、± `--keep-worktrees` |
| 架构与构建 | `--clarify-contract`、`--clarify-cmd`、`--design-cmd`、`--module NAME`（可重复）、`--dev-cmd`、`--fallback-dev-cmd` |
| 模块归属 | `--module-claim NAME=PATH`（可重复）、± `--enforce-claims` |
| 检查与发布 | `--test-cmd`、`--lint-cmd`、`--qa-cmd`、`--review-cmd`、`--fallback-review-cmd`、`--deploy-check-cmd`、`--pr-evidence` |
| 门禁策略 | ± `--require-distinct-reviewer`、± `--require-verified-provenance`、± `--allow-untested-promote`、± `--allow-noop-stages`（空跑演练） |
| 人工审批 | `--protected-branches`、`--protected-paths`、`--max-diff-files`、`--max-diff-bytes`、`--approve-checkpoint` |
| 审计 | `--audit-hmac-key-file`、`--audit-anchor-file` |
| 资源上限 | `--max-wall-seconds`、`--step-timeout-seconds`、`--max-tokens`、`--max-iterations`、`--max-cost-usd` |
| 执行环境 | `--sandbox-backend`、`--docker-image`、`--sandbox-user`、`--allow-env` |
| 直连 Codex | `--codex-dev-prompt`、`--codex-review-prompt`、`--codex-bin`、`--codex-tier`、`--codex-model`、`--trusted-codex-bin`、`--trusted-codex-sha256` |
| 修复与上下文 | `--fix-loop-mode`、`--control-plane-mode`（已弃用）、`--distilled-rules` |
| 外部 Jev | `--jev-mode`、`--jev-endpoint`（别名 `--jev-url`）、`--jev-model`、`--jev-env-file`、`--jev-timeout-ms`、`--jev-on-error`、± `--jev-send-code` |
| 诊断 | `--version`、`--self-test` |

### 报告与辅助命令

所有 `workflow_report.py` 子命令都必须传入 `--state-db PATH`。查询 `status` 和 `html` 默认读取最近一次运行，指定某次运行可加 `--run-id ID`；写操作必须显式提供 `--run-id`。

| 命令 | 选项 |
| --- | --- |
| `status` / `html` | 均支持上述审计参数。`status` 支持 `--json`、`--watch`、`--interval`、`--max-polls`；`html` 必须传入 `--out`。 |
| `pause`、`take-over`、`resume`、`repair-anchor` | 审计参数、`--reason`；`take-over` 必须传入 `--owner`。 |
| `claim` / `notice` | 声明归属用 `--module` 配可重复的 `--path`；发通知用 `--topic` 和 `--payload`。 |
| `claims` / `notices` | 可选 `--run-id`、`--json`；`notices` 还支持 `--topic`。 |
| `verify_workflow_gate.py --route` | `--task-kind`、`--module-count`、`--risk`、`--disjoint`、`--has-dod`、`--optimize`、`--evolve`、`--interactive-evolve` |
| `verify_workflow_gate.py --stage` | `--manifest`、`--repo-root`、`--state-db`、`--run-id`、两项审计参数及两项评审来源开关 |
| `verify_workflow_gate.py --self-test` | `--core-root`、`--tool-library-dir`（别名 `--tool-library-root`） |
| `workflow_mount.py` | `mount`、`status` 和 `unmount` 均需 `--workspace`。`mount` 支持 `--clients`、`--auth-mode`、`--no-git-exclude`；`unmount` 的 `--purge-state` 会删除账本。 |
| `harness_distill.py` | `--db`、`--policy`、`--max-rules`、`--min-hits` |
| `evolve_adapter.py` | `baseline`、`run` 和 `verify` 使用 `--program`、`--evaluator`、`--state-file`、`--timeout`。`run` 与 `verify` 接受 `--min-delta`、`--allow-tie`。`run` 还支持 `--mode`、`--profile`、`--config`、`--iterations`、`--openevolve-bin`、`--output-dir`、`--eval-timeout`、`--commit`。 |
| `package_release.py` | `--oss`、`--output`、`--tool-library-root`（别名 `--tool-library-dir`） |

## 执行边界

v5 固定了两个独立选项 `--builder-adapter` 和 `--reviewer-adapter`，对应 TOML 的 `builder_adapter` 和 `reviewer_adapter`。省略时保留原有命令选择逻辑。例如 `--builder-adapter claude --reviewer-adapter gemini --query '修复解析器' --test-cmd 'python3 -m unittest'`。请先配置本地登录与工具权限。实现方必须提交改动，编辑模式仍可能拒绝 Git 命令。

| 适配器 | 标准输出中的评审依据 | 身份与信任 |
| --- | --- | --- |
| `codex` | 直连 exec JSONL 的最后一条已完成助手消息 | 仅当可执行文件符合指定约束且会话有效时可验证 |
| `claude`（实验性，仅夹具） | Claude Code 成功结束时的 result | 可选的模型和会话标记，未经真实联调验证 |
| `gemini`（实验性，仅夹具） | 无头模式的 response，或成功结束前最后一轮助手增量 | 可选的 init 标记，未经真实联调验证，缺失字段保持未知 |
| `shell` | 命令输出的评审结论，支持 JSON | 自报或无身份信息 |

内置评审器默认要求在最后一条助手消息中返回 JSON 对象。Shell 评审器可写入标准输出。支持原始 JSON 或带 `json` 标记的代码块。新运行默认要求全部四个字段。旧版纯文本评审器可使用 `--no-require-structured-verdict` 或在 TOML 中设置 `require_structured_verdict = false`。别名 `--allow-legacy-verdict` 已弃用。续跑沿用已保存的策略，旧账本缺少该字段时继续兼容纯文本，禁止更改。

启用 `--require-review-isolation` 后，只有 Bubblewrap 或 Docker 能执行 REVIEW，续跑时禁止更改此设置。本机评审和模型推理评审在 Linux 支持时使用 Landlock 限制写入，并在运行后检查元数据。Landlock 无法阻止 `chmod` 等操作。REVIEW 分别记录 `runner_isolation` 和 `codex_sandbox_bypass`。

```json
{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"检查通过"}
```

只有 `PASS` 可以放行。`BLOCKED`、`REJECTED` 或 `FAIL` 均优先于放行结论。

显式选择时，仅 shell 可用对应的 `--dev-cmd` 或 `--review-cmd`。仅 Codex 可用对应的 `--codex-dev-prompt` 或 `--codex-review-prompt` 覆盖自动提示词。备用命令语义不变。工具输出和标准错误不能批准评审。

升级保持 schema 5.0。恢复时请沿用原公式、配置、适配器、任务及备用命令。待处理回滚会检查引用归属，即使固定的验证后端不可用也可完成。若分支已被其他提交推进，系统会停止并交由人工处理。详见[验证矩阵](docs/validation/compatibility-matrix.zh-CN.md)。

适配器负责准备命令和解析证据。核心运行时负责进程执行、预算、沙箱、可执行文件固定、信任判定、评审独立性、人工审批和 Git 合入。账本架构仍为 5.0，命令指纹算法保持不变，使用相同配置即可从已有检查点恢复。

只运行受信任的阶段命令。调度器在自己发起的 Git 调用中禁用了 hooks 和 FSMonitor，但各阶段传入的命令仍可能自行启动 Git 进程。命令静态检查能拦下一部分危险误操作。worktree 与主仓库共享 Git 对象库，也共享操作者的系统用户身份。

子进程会继承基础的用户、区域设置、路径、临时目录以及 Git 身份和配置变量。如需向阶段额外透传特定环境变量，用 `--allow-env NAME,OTHER_NAME` 显式放行。不要把密钥放进子进程环境。同一 UID 下的进程仍可能互相读取文件、检查或修改其他进程；要保护敏感文件，请改用独立系统账号或外部隔离。

### 执行配置

默认的 `--sandbox-backend local` 使用宿主机网络和当前系统用户。针对离线的 TEST、QA、lint 和部署检查，可以选用 `bubblewrap` 或 `docker --docker-image IMAGE`（仅用本地镜像，不拉取）。这两种 Linux 隔离模式基于已跟踪普通文件的只读快照运行，仅挂载临时可写的 `/tmp`，不包含 Git 管理目录、操作者主目录、账本、socket 和未跟踪文件。不要把密钥留在源码或受信任的运行时镜像里。不支持的隔离请求会直接失败（fail closed）。Codex 推理阶段保留网络访问以及它自身的沙箱和审批参数。操作者传入的 Shell 命令默认视为受信任。

`--sandbox-backend os-user --sandbox-user USER` 需要特权监管进程、用于验证阶段的 Bubblewrap，以及预先建好的低权限账号（配好独立的模型登录态和对应的 worktree 访问权限）。账本、密钥和锚点文件的访问权限必须限制在监管进程范围内。直接调用 Codex 时，程序通过 Linux procfs 打开已校验哈希的密封文件描述符，这一机制依赖 Linux。`#!` 解释器、导入的第三方依赖以及相对启动器的路径不在二进制哈希钉住的范围内。

自动重试最多 3 次，且仅在满足以下全部条件时触发：哈希钉住的直接调用、会话建立前的传输错误、工作区干净无改动、预算尚有余量。每次重试和等待都计入原始超时上限。操作者显式配置的 fallback 与此独立，可能会丢弃失败构建方未提交的改动。非法 JSONL 输出只会落盘一条失败回执。

## 独立控制项

两套控制默认均为 `off`。本地 `--fix-loop-mode shadow|enforce` 用于观察或强制执行最多 3 轮修复上限，并检测重复失败。已弃用的 `--control-plane-mode` 别名只作用于这个修复循环。

## Jev 是什么？（可选的外部控制平面）

Jev 根据阶段信息给出执行建议。默认关闭，调度器不会向 Jev 发出任何请求。只有显式启用远程模式并配置 `--jev-url` 或下列等效地址后，才会发起请求。此设置不限制代理或阶段命令自行联网。

`--jev-mode shadow|advisory` 用于显式开启可选的远程评估。通过 `--jev-endpoint`（别名 `--jev-url`，配置项 `jev_endpoint` 或 `jev_url`）或环境变量 `JEV_BASE_URL` 指定地址，优先级为命令行 > 配置文件 > 环境变量。只填域名或 `/v1` 前缀时会自动补全为 `/v1/systemone`。除本地回环测试外必须使用 HTTPS。进程环境变量 `JEV_API_KEY` 的优先级高于 `--jev-env-file` 中的赋值；密钥文件权限必须严格设为 `0600`。

Jev 是可选的外部服务。开启后会向所配服务商发送数据，并可能按对方条款计费。启用前请先确认服务商的数据留存策略。

`advisory` 模式需要凭据；`shadow` 模式只记录结果，不干预执行。发往远程的输入默认只包含阶段结果摘要、计数和部分失败标识，源码、原始输出和失败哈希都留在本地。显式传入 `--jev-send-code` 后，才会附带截断并脱敏后的 diff 片段和测试输出；二进制文件、符号链接或边界不清的证据会被扣留。账本会记录调用地址、schema、模型、授权状态、精确请求体哈希和字节数。`advisory` 可以请求暂停以待人工复核，最终是否合入仍由本地门禁决定。远程故障时默认升级为人工介入，传入 `--jev-on-error local_fallback` 可在断连时继续按本地决策推进。

**外发脱敏边界。** 开启 `--jev-send-code` 后，过滤后的 diff 片段上限为 4,096 字符，测试输出上限为 2,048 字符。脱敏器会遮蔽已知凭据格式、敏感变量赋值、PEM 私钥块和绝对路径，也会遮蔽独立的 64 位十六进制串（包括校验和）以及引号或赋值中连续 16 位以上的数字（包括数字 ID）。对引号或赋值中长度不少于 16 个字符的片段，还会检查 Shannon 熵（阈值 ≥ 3.8 bit/字符）。单靠熵值检查会豁免 40 位十六进制 Git ID、UUID、常见标识符和普通文件路径。高熵的非敏感内容也可能被误拦；而短密钥、拆分拼接、编码变形、低熵或长得像普通标识符的密钥及个人数据仍可能漏网。只应对已经允许发往该服务的内容开启此项。

传入 `--lint-cmd` 可要求 lint 检查通过才放行。修复循环在比较兼容的 unittest 或 pytest 摘要时，依次看退出状态、失败数和配置的 lint 错误数。连续两轮停滞会触发一次复检。无法识别格式的测试输出仍保留签名和 diff 重复检测。无论哪种情况，只有命令成功退出才算过关。

生成的 Codex 提示词只带当前阶段所需的上下文。`--distilled-rules PATH` 读取 `harness_distill` 报告，在保守的 512 字节预算内挑出匹配规则。不可信数据用随机分隔标记包裹，但这不能保证防住提示词注入。

## Formula 与状态转移上限

用 `--formula` 指定 `feature`、`bugfix`、`refactor`、`evolve` 或本地 formula 文件路径。原有的 v4 默认流程依然可用。[feature formula](formulas/feature.json) 展示了 v5 的 JSON 结构。续跑时必须沿用相同的 formula 和执行配置。

每个 v5 执行图都有整数上限 `max_transitions`（默认 256）。审计账本会把每次阶段启动（含传输重试）和每条图边流转（含重试、复检、续跑）都计入总数。`--max-iterations 0` 只关闭单独的阶段调用次数限制。流转额度耗尽后任务会以 `TRIPPED_GRAPH` 停机，安全回滚仍可正常执行。

必经主路径为 `INIT` → `BUILD` → `VERIFY` → `RELEASE` → `DONE`。`VERIFY` 可以打回 `BUILD` 重试，也可以触发 `VERIFY` 复检。图边可附加 `when` 条件，例如在重试边上写 `{"op":"gt","field":"fail_count","value":1}`。字符串字段 `mode`、`event`、`stage` 和整数字段 `round`、`fail_count` 都支持 `eq` 和 `in`，整数字段还支持 `gt`。指标缺失时条件判假。formula 不能跳过必检门禁，也不支持执行任意表达式。调度器会在首次运行时钉住 formula 摘要。

## 人工审批

通过逗号分隔的 glob 模式配置 `--protected-branches 'main,release/*'` 和 `--protected-paths 'src/auth/**,infra'`。设置 `--max-diff-files N` 或 `--max-diff-bytes N` 后，候选改动超过阈值就会暂停，字节数包含二进制 Git patch。`advisory` 升级也可以在评审前暂停运行。

当调度器返回 `AWAITING_APPROVAL`（退出码 3）时，先查看确定性摘要和实际 diff，再带上相同的仓库目录、数据库、formula、预算和安全参数续跑，并补全尚未通过的门禁命令。以默认配置放行受保护发布时，在仓库根目录执行：

```sh
python3 -B /path/to/scripts/workflow_runner.py --repo . \
  --resume "$RUN_ID" --approve-checkpoint "$CHECKPOINT_ID"
```

在交互式 TTY 中手动输入检查点 ID 即可确认。审批有效期为 1 小时，绑定范围覆盖运行 ID、仓库、HEAD、目标引用及 SHA、候选提交、diff 摘要和策略。用过的 ID 不能复用；如果在合入前中断，需要重新生成检查点。常规的接管或续跑命令无法替代检查点审批。

**TTY 确认只提供操作摩擦。** 与操作者同用户的代理仍可能模拟终端或改写同用户状态。要做到操作系统级隔离，需要启用 `OsUserBackend`，配独立低权限代理账号，将账本与凭据权限限定给操作者，并限制对监管进程及其终端的访问。终端提示本身不提供密码学身份证明。

## 合入恢复

调度器在执行 Git 事务前，会先记录旧引用、新引用以及一条合入归属权引用。恢复阶段会拿当前真实引用与记录的意图做比对。如果部署检查失败，系统会按逆序执行补偿，每恢复一步都写入一条 `compensation_executed` 审计事件。即便在某条引用恢复后进程崩溃，续跑也不会把同一次 CAS 重复执行两遍。遇到分支分叉、归属权丢失或不可逆操作时，会交由操作者人工处理。部署检查脚本本身必须幂等可重入；Git 补偿无法撤销已经发生的外部部署。

## 审计与恢复

把账本、HMAC 密钥和外部锚点放在各阶段 worktree 之外。在调度器、报告命令和门禁校验中统一传入 `--audit-hmac-key-file PATH`（或 `NA_AUDIT_HMAC_KEY_FILE`）以及 `--audit-anchor-file PATH`。密钥按文件原始字节读取（包含换行符），权限须设为 `0600`，长度不少于 32 字节随机数据，过短会被拒绝。

对 `status`、`html` 和 `--inspect` 来说，只要传入密钥或锚点中的任意一项，就会校验所选运行记录的完整事件链（即便界面只展示最近几条事件）。命令行密钥参数优先级高于环境变量。带签名的运行记录必须提供对应密钥；只给锚点时，会校验无签名链与外部锚点是否一致；只给密钥时，只验签名链本身，不核对外部锚点。两者都传则两项都验。

```sh
export NA_AUDIT_HMAC_KEY_FILE="$KEY"
python3 -B scripts/workflow_report.py status --state-db "$DB" --json --audit-anchor-file "$ANCHOR"
python3 -B scripts/workflow_report.py html --state-db "$DB" --out run.html --audit-anchor-file "$ANCHOR"
python3 -B scripts/workflow_runner.py --db "$DB" --inspect --audit-anchor-file "$ANCHOR"
```

校验通过时 `audit_status` 为 `verified`；发现不匹配会在写出报告前以非零退出码终止。如果密钥和锚点都没传，JSON 中会输出 `"audit_status": "not_verified"`，纯文本、HTML 命令输出及 HTML 顶部横幅都会标注 `audit_status: not_verified`。`--watch` 模式会在每次轮询时重新校验。工作流本身的状态（如 `DONE`）与审计校验结果相互独立。

哈希链和外部锚点用于发现数据损坏和意外改动；如果某个进程同时能读到密钥又能改写两处存储，依然可以伪造历史。校验操作本身是只读的。如果崩溃导致 SQLite 比外部锚点多出一条事件，续跑时会先校验链并精确修复前缀再继续。如需显式修复锚点，执行：

```sh
python3 -B scripts/workflow_report.py repair-anchor --state-db "$DB" --run-id "$RUN" \
  --audit-anchor-file "$ANCHOR" --audit-hmac-key-file "$KEY"
```

无签名运行记录可省略密钥参数。只有空无签名运行或仅含一条合法创世事件时，才允许从缺失条目中恢复；其他任何不匹配情况都应先排查原因，再考虑恢复受信任的数据库和锚点副本。

## 验证与打包

以下命令以非 root 用户身份运行。如果没有相邻的 `tool-library`，门禁只检查核心仓库，并输出 `"tool_library_status": "not_present_skipped"`；存在相邻库时会自动一并检查。如果显式指定了库路径但缺失或结构损坏，校验会直接失败。

```sh
python3 -B -m unittest discover -s tests
python3 -B scripts/verify_workflow_gate.py --self-test
python3 -B evals/runner_smoke.py
python3 scripts/bench_lifecycle.py --smoke --json

# 可选：检查配套工具库
TOOLS="$HOME/neon-tools/tool-library"
python3 -B scripts/verify_workflow_gate.py --self-test --core-root "$PWD" --tool-library-root "$TOOLS"
python3 -B -m unittest discover -s "$TOOLS/tests"
```

默认的 Promptfoo 配置使用离线 Python runner。7 条提示词与评分用例位于 `evals/promptfoo.semantic.yaml`，运行这些用例时需显式指定模型 provider。

发布打包脚本要求两个项目都处于干净的 Git 工作区。它会归档两个提交中的已跟踪文件、剔除字节码，并对解压出的每个文件逐一核验。默认生产包保留设计历史；`--oss` 开源包会剔除 `docs/history/`，并校验公开项目文件及两份 MIT 许可证是否齐全。打包脚本优先查找同级目录的 `tool-library`，其次查找 `~/neon-tools/tool-library`。请在核心仓库根目录执行：

```sh
python3 -B scripts/package_release.py       # /tmp/neon-astra-dev-team-v5.1.2-prod-bundle.zip
python3 -B scripts/package_release.py --oss
BUNDLE=/tmp/neon-astra-dev-team-v5.1.2-oss.zip
VERIFY=$(mktemp -d)
unzip -q "$BUNDLE" -d "$VERIFY"
(cd "$VERIFY" && sha256sum -c SHA256SUMS)
```

`BUILD_METADATA.json` 记录了两个仓库的提交号、运行环境要求和 UTC 构建时间。`SHA256SUMS` 覆盖元数据文件和两棵源码树（不含校验文件本身）。这验证的是**完整性**——任何能替换压缩包的人同样可以替换包里的校验文件。要验证**真实性**，请把压缩包摘要与独立发布的可信摘要比对，或核验可信签名。

## 许可证与商标

本项目采用 [MIT License](LICENSE) 分发。另见[贡献指南](CONTRIBUTING.zh-CN.md)、[安全漏洞报告](SECURITY.zh-CN.md)与[变更日志](CHANGELOG.zh-CN.md)。文中提及的第三方产品名称和商标归各自所有者所有，引用外部服务商和工具不代表存在隶属或背书关系。
