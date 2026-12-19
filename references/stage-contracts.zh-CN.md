# 阶段契约、自动路由与验收标准

[English](stage-contracts.md) | 简体中文

`scripts/workflow_runner.py` 调用 `na_core` 对仓库加锁、将各阶段检查点写入 `.neon-astra/state.db`（SQLite WAL 模式），并在独立的 Git worktree 中集成提交。路由决策使用 `scripts/verify_workflow_gate.py --route`；阶段门禁校验使用 `--stage <design|module|optimization|release> --manifest <file> [--repo-root <path>]`。

## v5.1.0 准入与恢复规则（Schema 5.0）

v5 契约将 `--builder-adapter` 与 `--reviewer-adapter` 独立解耦，TOML 配置对应 `builder_adapter` 与 `reviewer_adapter`。两项均省略时保持原有命令选择方式。任务内容通过 `--query` 传入，例如：`--builder-adapter claude --reviewer-adapter gemini --query 'Fix the parser' --test-cmd 'python3 -m unittest'`。使用前请先完成本地 CLI 认证与工具权限配置。构建阶段必须自行提交改动；部分提供商的编辑模式仍可能拒绝执行 Git 命令。

| 适配器 | 标准输出（stdout）上的评审证据 | 身份与可信等级 |
| --- | --- | --- |
| `codex` | 直接 `exec` JSONL 流中最后一条已完成的助手消息 | 仅在匹配操作者固定指纹（pin）且会话有效时为已验证（verified） |
| `claude` | 成功结束的 Claude Code 终端结果 | 若存在则记录其上报的模型与会话，属未验证（unverified） |
| `gemini` | 无头模式响应，或最终助手增量输出并伴随成功状态 | 可选 init 标记，未验证；缺失字段保持 unknown |
| `shell` | 命令输出的裁决文本（含结构化 JSON） | 自报标记或无 |

只有 `shell` 接受对应的 `--dev-cmd` 或 `--review-cmd`；只有 `codex` 接受对应的 `--codex-dev-prompt` 或 `--codex-review-prompt`（用于覆盖其默认生成的提示词）。兜底命令（fallback）保留原有命令语义。工具输出与 stderr 不能批准评审。

升级时保持 Schema 5.0 不变。续跑（resume）必须提供相同的 formula、配置、适配器选择项、任务与兜底链。存在待完成回滚时，运行器会在恢复引用前核对所有权，且可在不依赖已固定验证沙箱的情况下完成回滚。若目标分支已被外部推进，则停止并交由操作者处理。完整验证结果见[兼容性与验证矩阵](../docs/validation/compatibility-matrix.md)。

Formula Schema `5.0` 仅接纳边和谓词均通过校验的有界图。配置叠加顺序为：formula 默认值 → 显式配置与 preset → CLI 覆盖项。续跑会绑定图与 formula 摘要；显式适配器运行还会将双端适配器选择、实际生效命令、Codex 参数、pin 与兜底链写入审计记录。旧版运行保留原有命令指纹。

Claude 使用 print 模式加 verbose stream JSON，仅成功终止的最终结果提供文本。Gemini 使用无头 stream JSON，遇到工具或用户边界会丢弃此前的增量片段。缺失终止结果、JSON 格式损坏、会话冲突或 stdout 截断均按 fail-closed 失败处理。Claude 的输入统计包含缓存读取与创建；Gemini 聚合计数取上报总量与按模型累计值中的较大者。未上报成本时无法强制执行提供商侧费用上限。两者均在宿主机当前用户权限下本地运行并依赖各自权限配置，均不满足已验证来源（verified provenance）。

直接调用 Codex 需要合法的 JSONL 事件流与单一一致的会话。仅 stdout 上最后一条已完成的 `agent_message` 可授予批准；工具事件、诊断日志与 stderr 均不能批准。任一流中出现显式拒绝都会阻断批准。Shell 的执行者标记属于自报信息。核心层负责将已验证会话绑定到固定的可执行文件与配置模型、检查构建者与评审者独立性，并依据实测耗时强制执行超时与预算限制；提供商上报的耗时仅供参考。适配器无权授予 TTY 审批或修改 Git 引用。

- `workflow_runner.py init [--output PATH] [--force]` 用于生成起步配置文件。仅显式传入 `--config PATH` 时才会覆盖 formula 默认值，且 CLI 参数优先级最高。
- `--doctor [--json]` 针对运行时、存储与沙箱后端输出 `PASS`、`WARN`、`FAIL` 或 `UNKNOWN`。INIT 与 RESUME 若在 worktree、Git common 目录、实际解析的 DB 或外部 anchor 路径上检测到网络文件系统，将直接拒绝，除非显式传入 `--allow-network-fs`。
- INIT 只解析一次 `--sandbox-backend auto`，优先级为 Bubblewrap > 已配置的 Docker > local。在构造后端之前，先将具体档位、`require_sandbox`、`allow_network_fs` 与 `sandbox_posture` 持久化到 `policy_json`。`sandbox_posture` 记录 `requested`、`resolved`、`verification`、`agent_inference`、`shell_commands` 与 `selection_reason`。
- `--require-sandbox` 在缺少可隔离 LINT、TEST、QA 与 deploy-check 的能力时直接失败。Bubblewrap 与 Docker 仅隔离验证类阶段，Shell BUILD/REVIEW 与模型推理不在该隔离边界内。RESUME 仅核验账本中的固定配置而不会重新探测降级；待完成回滚无需启动沙箱后端即可收尾。
- `workflow_report.py backup --db DB --output COPY --verify` 使用 SQLite 在线备份 API。启用 HMAC 时需提供原密钥文件；需要协同快照时传入 `--anchor-path PATH [--anchor-output COPY]` 以加锁导出 anchor。发布前先执行完整性与审计链校验，单个文件各自原子替换，绝不回卷在线 anchor。

## 设计与发布决策

1. Neon（High）起草 `DESIGN.md`，明确约束、文件归属与可测试的验收标准。
2. Astra（High）以只读方式审计，指出缺口并提出更严格的约束，但不直接修改草稿。
3. Neon（High）消解阻塞项，定稿并锁定 `DESIGN.md`。重新打开锁定需要明确批准。

评审针对 `NA_CANDIDATE_SHA` 指向的集成提交进行。常规改动仅由 Neon（High）评审；核心改动或复杂重构由 Neon（High）与 Astra（Xhigh）并行只读评审，待两份报告均完成后合并结论，输出单一裁决。

REVIEW 阶段会收到 `NA_VERIFICATION_EVIDENCE_PATH`：优先指向 TEST 回执，TEST 禁用时依次回退至 QA、LINT；若未配置任何验证则为空。每次执行的检查都会在候选 worktree 之外写入 `.neon-astra/verification-<run_id>-<stage>.json`，包含阶段名、run ID、base/candidate SHA、命令 SHA-256、退出码、通过标志与时间戳。评审端应将其与 `NA_RUN_ID`、`NA_BASE_SHA`、`NA_CANDIDATE_SHA` 交叉核对。[参考评审脚本](../examples/review_gate.py)会拒绝缺失或过期的回执。注意：同用户进程仍可修改这些文件。

**无阻塞即放行（Ship unless blocking）。** 仅 BLOCKING 级别问题可否决晋升，且必须说明正确性缺陷、数据安全风险或主路径回归的触发条件与影响。风格建议与细节吹毛求疵属于 NON-BLOCKING，可随本次合并。存在未解决阻塞项输出 `BLOCKED`，否则输出 `PASS`。必选测试失败、缺少明确肯定的裁决或缺少必选评审，仍会阻止晋升。

仅按需挂载 Codex CLI 与 tool-library 能力，单次最多选用 3 个 MCP，用完即卸载。本地晋升不代表授权对外发布；默认绝不自动 push 或部署生产环境，两类操作均需显式批准。

## 运行器配置

通过 `--formula feature`、`--formula bugfix`、`--formula refactor`、`--formula evolve` 或 `--formula ./team.toml` 提供工作流默认值。内置模板提供标准模式、超时与迭代上限，项目命令需另行传入。`--config` 及其 `--preset` 会覆盖 formula 默认值，显式 CLI 参数优先级最高。

全新运行时，`--sync-main` 会先从 `origin` 拉取所选基线分支再记录起始 SHA。它要求工作区干净且仅接受 fast-forward；本地分支已领先时保持领先；出现分叉则中止运行且不移动分支。该选项默认关闭，续跑或缺少 `origin` 时跳过。TOML 中可设 `sync_main = true`，并可用 `--no-sync-main` 覆盖。

可选的 `--clarify-cmd` 会在 DESIGN 或 BASELINE 之前，于 `pre_merge_sha` 的干净游离 worktree 中执行，且不得修改工作区。非零退出会阻断设计阶段并记录失败的 CLARIFY 检查点，重试时需再次提供该命令。`--clarify-contract PATH` 则独立接收一个非空常规文件（拒绝符号链接），将其 SHA-256 固定到运行策略中；各阶段通过 `NA_CLARIFY_CONTRACT` 获取绝对路径，通过 `NA_CLARIFY_SHA256` 获取摘要，续跑时会复核摘要。

失败运行、回滚与熔断会按次向 `.neon-astra/lessons.jsonl` 追加一条 JSON 记录（含时间、run ID、状态、阶段、错误、模式与候选 SHA）。若启动时存在常规 lessons 文件，子命令会收到 `NA_LESSONS_PATH`；运行器拒绝通过符号链接写入。执行 `workflow_mount.py unmount --purge-state` 会一并清理 lessons 与其余本地状态。

凡需要晋升的运行（含续跑）必须提供 `--test-cmd`，只有显式传入 `--allow-untested-promote` 才允许无测试晋升。集成完成后，TEST 与可选 `--qa-cmd` 按序在 `NA_CANDIDATE_SHA` 上运行，随后进入独立 REVIEW。每个命令必须返回 0 且不修改候选提交。Dry run 永远不会晋升。

DONE 阶段会生成 `.neon-astra/pr-evidence-<run_id>.md`，可用 `--pr-evidence <path>` 指定新路径；`workflow_mount.py unmount --purge-state` 会清除默认报告与账本。将 manifest 与账本交叉核验时，向 `verify_workflow_gate.py` 传入 `--state-db <path> --run-id <id>` 或在 manifest 中写入 `state_db` 与 `run_id`。通过且未跳过的 TEST 必须匹配该次运行的候选提交以及 manifest 中的 `candidate_sha`。

`python3 scripts/workflow_runner.py --config workflow.toml --preset ci --max-tokens 8000` 仅在显式指定时读取 TOML。键名采用下划线形式的 CLI 参数名，重复的 `--module` 使用 `modules` 数组。优先级从低到高依次为：`[defaults]` → 选中的 `[presets.NAME]` → 顶层选项 → `[overlay]` → 显式 CLI 参数。CLI 传入的模块会整体替换配置列表；可用 `--no-keep-worktrees` 或 `--no-allow-noop-stages` 覆盖为 `true` 的配置项。

```toml
[defaults]
modules = ["core"]
max_tokens = 4000

[presets.ci]
max_tokens = 6000
keep_worktrees = false

[overlay]
step_timeout_seconds = 120
```

## 并行 Worktree 协同

操作者在启动任何子阶段之前预先声明路径归属，例如在运行器命令中加入：

```bash
--module api --module-claim api=src/api/ --module-claim api=tests/test_api.py --enforce-claims
```

对应的 JSON 写法为 `{"module_claims":{"api":["src/api/","tests/test_api.py"]}}`。不可信子阶段绝不能直接写入 `state.db`；在 BUILD 期间修改路径声明会触发防篡改封条告警。操作者可通过 `workflow_report.py claims --state-db PATH --run-id ID --json` 查看归属，并用 `notice` / `notices` 交换接口变更通知。路径与通知内容中切勿包含密钥。

跨模块修改始终判定失败。开启 `--enforce-claims` 后，每一处变更路径都必须归属当前编辑模块。BUILD 与 REVIEW 可输出 `ACTOR_MODEL` 与 `ACTOR_SESSION_ID` 作为自报身份；运行器会阻止自审，开启 `--require-distinct-reviewer` 时会拒绝匿名评审。

## 恢复与故障切换

续跑时，运行器会先核验受管 BUILD 与集成 worktree 的身份，再中止中断的 merge、rebase 或 cherry-pick。每个自愈后的 worktree 都会记录 `GIT_SELF_HEALED` 及已中止的操作；无关的脏文件仍会阻止复用。

配置 `--fallback-dev-cmd` 或 `--fallback-review-cmd`（TOML 为 `fallback_dev_cmd` 与 `fallback_review_cmd`）后，主命令非零退出或单步超时时允许一次备选重试。运行器会记录包含主命令用量与退出详情的 `STAGE_FAILOVER`。主备命令均计入迭代、时间与用量上限；续跑复用检查点时需提供相同的命令对。

- BUILD 仅在受管分支仍停留在构建基线时允许重试；重试前会丢弃该模块 worktree 中的半成品修改与未跟踪文件（含被忽略文件），已完成提交则予以保留。
- REVIEW 仅在候选提交未变且无显式拒绝时允许重试。评审者一旦给出 `BLOCKED` 等否决意见，即便命令同时报错也会阻止晋升；退出码为 0 但缺少肯定裁决同样无法通过门禁。备选评审者必须独立通过全部相同检查。

## 报告与人工接管

`python3 scripts/workflow_report.py status --state-db .neon-astra/state.db` 查看最近一次运行的检查点、用量与最近 20 条审计事件；指定单次运行加 `--run-id ID`。附加 `--json --watch --interval 2 --max-polls 10` 可按轮询输出单行 JSON，直到任务停止或达到轮询上限。`html --state-db .neon-astra/state.db --out report.html` 生成包含完整审计链的离线 HTML 报告。

人工交接使用 `pause`、`take-over --owner NAME` 或 `resume`，配合 `--state-db PATH --run-id ID` 及可选 `--reason TEXT`。正在执行的命令可正常跑完并写检查点；运行器会在阶段边界停下，并在晋升前再次检查状态。执行 `resume` 写入 `RESUMABLE` 后，用原命令加 `--resume ID` 继续运行。

`workflow_runner.py --max-iterations N` 限制跨重试与续跑的非缓存阶段启动次数。每个模块构建单独计数，每次全新集成计一次；被跳过的命令与缓存命中不消耗次数。触发上限会记录 `TRIPPED_MAX_ITERATIONS` 并以退出码 `3` 退出。续跑时可调高上限或传 `0` 禁用；新运行默认不限。

## 自动路由（`--route`）

```bash
python3 scripts/verify_workflow_gate.py --route \
  --task-kind <docs|config|feature|refactor|bugfix|algorithm|optimization> \
  --module-count <N> --risk <low|medium|high> [--disjoint] [--has-dod] [--optimize]
```

- **模式（Mode）**：`optimization_loop`（`--optimize` 或 `task_kind=optimization`）；`ultra`（`module_count>=2` 且 `--disjoint`）；`persistent`（`--has-dod` 且为代码任务）；其余为 `standard`。
- **开发档位（Dev Tier）**：`medium`（非 `optimization_loop` 下的 `docs|config`）；`max`（`algorithm` + `high` 风险）；`persistent`（`persistent` 模式）；其余为 `high`（含 `optimization_loop` 第 1–2 轮）。
- **请求 Astra 评审时的档位**：`max`（`algorithm` + `high` 风险）；`ultra`（`ultra` + `high` 风险）；其余为 `xhigh`（优化循环第 3 轮）。
- **红队检查（Red-Team）**：`ultra`、`optimization_loop` 或 `high` 风险时为 `true`。
- **运行器映射**：`--route` 输出可直接传给 `workflow_runner.py` 的 `runner_mode`（`optimization_loop` | `standard`）与 `runner_codex_tier`（`persistent` 映射为 `high`）。

## Codex CLI（`gpt-6.3-astra`）调用规范（零 API Key）

| 角色 / 档位 | 已验证的 `codex exec` 参数（`codex-cli 0.177.x`，`stdin=DEVNULL`） |
| --- | --- |
| Build（`medium` / `high`） | `-m gpt-6.3-astra -c model_reasoning_effort=<tier> -C <wt> -s workspace-write --ephemeral --approve-for-me --json` |
| Review（`xhigh`） | `-m gpt-6.3-astra -c model_reasoning_effort=xhigh -C <integ_wt> -s read-only --ephemeral -c 'approval_policy="never"' --json` |

## 门禁 Schema

独立的发布 manifest 校验器要求两轮评审，适用于双评审路径；常规改动使用运行器自带的单次肯定评审门禁；优化循环继续适用独立的 R3 契约。

- **Design（`stage1_design.json`）**：`stage: "design"`，`architect_model` 与 `design_reviewer_model` 不可相同，非空 `design_doc_path`，`design_review_verdict: "APPROVED"`，`open_blockers: 0`，`requirements_locked: true`。
- **Module（`stage2_module.json`）**：`stage: "module"`，`module_name`，`worktree_isolated: true`，`worktree_path`（`.git` 为 `gitdir:` 指针），`developer_model` 与 `module_acceptor_model` 不可相同，非空 `allowed_files` / `modified_files`（传 `--repo-root` 时会用真实 `git diff` + `git status` 含删除和重命名路径核对 `allowed_files`），`test_command`，`test_exit_code: 0`，`skipped_tests: 0`，`evidence_output`。`Persistent` 模式额外要求 `completion_criteria`、`independent_quality_audit_passed: true`、`no_unapproved_spend_or_publish: true`；`Ultra` 模式额外要求无冲突的 `peer_worktrees`。
- **Optimization（`stage_optimization.json`）**：`stage: "optimization"`，`worktree_isolated: true`，`worktree_path`，`baseline_recorded: true`，`baseline_test_exit_code: 0`，`1 <= rounds_completed <= 3`，`max_rounds: 3`，`auto_stopped: true`，各轮 `round_commits` 互不相同（传 `--repo-root` 时对照真实 Git 历史核验），独立 R3（`round3_reviewer_model != round1_2_developer_model`，或同时提供且不等的 `developer_session_id` 与 `round3_session_id` 且 `round3_reasoning_tier` 为 `xhigh` / `max`），`tests_deleted: 0`，`skipped_tests: 0`，`final_test_exit_code: 0`，若 `ui_changed` 则 `browser_test_exit_code: 0`，`report_sections_complete: true`，非空 `report_path`。
- **Release（`stage3_release.json`）**：`stage: "release"`，`round1_acceptor_model`（Neon）!= `developer_model`（Astra），独立 R2（`round2_reviewer_model != developer_model`，或同时提供且不等的 `developer_session_id` 与 `round2_session_id` 且 `round2_reasoning_tier` 属于 `xhigh` / `max` / `ultra` 同时 `round1 != round2`），`round1_verdict: "PASS"`，`round2_verdict: "PASS"`，`test_exit_code: 0`，`skipped_tests: 0`，`deploy_check_exit_code: 0`，`unresolved_blockers: 0`，`fix_rounds_used <= min(max_fix_rounds, 3)`，`release_tag`，`release_notes_path`。
- **能力发现（可选）**：`capability_discovery: {selected_mcp_count <= 3, secrets_on_disk: false}`。

## 生产验收标准（`workflow_runner.py`）

退出码：`0` DONE | `1` FAILED/LOCKED | `2` USAGE | `3` CIRCUIT_BREAKER | `4` `BLOCKED_MERGE_CONFLICT` | `5` `ROLLED_BACK`。

1. **SQLite WAL + 仓库锁**：阶段状态、用量与审计事件在 `.neon-astra/state.db` 中单事务原子提交；排他 `flock` 阻止并发运行。
2. **并行 Worktree 与原子集成**：各模块在并行 worktree 中构建（必须干净提交，未提交改动直接报错并保留 worktree），并在专用 `_integrate` worktree 中合并；发生冲突时目标分支 100% 保持原样。
3. **集成评审与裁决门禁**：评审在 `_integrate` 中针对 `NA_CANDIDATE_SHA` 运行；即便退出码为 `0`，输出含 `BLOCKED` / `REJECTED` / `FAIL` 仍直接拒批。
4. **防篡改续跑**：检查点绑定 `cmd_fingerprint`、`input_sha`、`commit_sha` 与命令 `stdout_sha256`，并同时保留 `original_limits` 与经审计的 `--resume` 限额覆盖；处于终态 `DONE` / `ROLLED_BACK` 的运行不可续跑。
5. **进程组熔断与 CAS 回滚**：通过 `start_new_session=True` + `os.killpg` 回收整棵子进程树；共享累计墙钟时间与执行后 token/成本校验覆盖含 `deploy_check` 在内的所有阶段；通过原子 `git update-ref` CAS 完成晋升与回滚，不干扰无关检出目录。

## OpenEvolve 集成（`--formula evolve`）

针对带评分函数的算法、内核、启发式规则或提示词演进，使用 `verify_workflow_gate.py --route --task-kind algorithm --evolve`（零 Key 交互式 Ask-Tell 演进用 `--interactive-evolve` 配合 `openevolve-step`）路由，并将 `--formula evolve` 与 `scripts/evolve_adapter.py` 搭配使用：

```bash
python3 scripts/workflow_runner.py --repo <repo> --formula evolve --module kernel \
  --design-cmd "python3 scripts/evolve_adapter.py baseline --program kernel.py --evaluator evaluator.py" \
  --dev-cmd "python3 scripts/evolve_adapter.py run --program kernel.py --evaluator evaluator.py --profile daily --iterations 20 --commit" \
  --test-cmd "python3 -m unittest discover -s tests" \
  --qa-cmd "python3 scripts/evolve_adapter.py verify --program kernel.py --evaluator evaluator.py" \
  --review-cmd "<独立的 Neon/Astra 只读防作弊评审命令>"
```

- `baseline` 校验 `EVOLVE-BLOCK-START` / `EVOLVE-BLOCK-END` 标记配对、计算初始程序的有限 `combined_score`，并将 `evaluator.py` 的 SHA-256 固定到 `<repo>/.neon-astra/evolve-state.json`。
- `run` 调用 `openevolve-run`（自动查找 `PATH` 与 `~/.local/bin`），用固定评估器独立复测最佳候选，无提升则拒绝且不改写 `--program`；指定 `--commit` 时仅提交 `--program`。
- `verify` 在 QA 阶段只读运行，确认 `evaluator.py` 未被篡改且集成候选严格优于基线。晋升后 `.neon-astra/pr-evidence-<run_id>.md` 会自动记录基线到最优分数的增幅。

## 信任边界

- **路径声明（Claims）**按路径段边界覆盖精确文件与目录前缀。Git 的 `core.ignorecase` 控制重叠检测与提交 diff 的大小写折叠（含重命名两端）。绝对路径、通配符、路径穿越以及任何大小写形式的 `.git` 组件均属非法。
- **执行者证据（Actor evidence）**来自直接 `codex exec --json` 调用，运行器会记录解析后的可执行文件路径与 SHA-256。未固定指纹的 Codex 即使位于系统目录，也只获得 `unverified_cli_json`。要在 `--require-verified-provenance` 下获得 `verified_cli_json`，必须显式提供 `--trusted-codex-bin PATH` 或 `--trusted-codex-sha256 HEX`（或对应配置项）；两者同设时须同时匹配。路径固定信任该路径的替换，不可变构建建议优先用摘要固定。Pin 仅控制可信验证，不控制命令执行权限。
- **严格校验**适用于所有 BUILD 模块与 REVIEW。需同时向运行器和门禁（配合 `--state-db PATH --run-id ID`）传入 `--require-verified-provenance`。通过 `-m`、`--model` 或 `-c model=...` 标识模型；否则回退读取 `$CODEX_HOME/config.toml` 或 `~/.codex/config.toml` 的顶层模型配置。该模型标签仅反映操作者配置，`codex exec --json` 不对其进行密码学证明。Codex CLI 0.177.4 在 `thread.started` 中上报线程 ID；仅 `thread.started`、`session.started`、`turn.completed` 与 `response.completed` 提供 JSONL 身份证据，自定义 stdout 仍视为未验证。
- **账本完整性**在运行期间覆盖 runs 列、检查点、claims 与审计事件。首次可写打开会将旧账本按 SHA-256 迁移；门禁会校验每条链接以及单次运行的事件计数与链头，但无法在进程退出后鉴别任意检查点或策略列的篡改。
- **带密钥审计**通过 `--audit-hmac-key-file PATH`（或 `NA_AUDIT_HMAC_KEY_FILE`）为新运行启用 HMAC-SHA256。文件权限必须严格为 `0600`，至少包含 32 字节随机数据，整个非空文件内容（含末尾换行）均作为密钥。未配密钥的运行使用 SHA-256。续跑、报告交接命令与门禁校验必须传入相同参数；缺少或错误的密钥会导致签名链校验失败。
- **外部锚点（External anchors）**通过 `--audit-anchor-file PATH` 启用。每次 SQLite 提交后，运行器都会原子替换一个将 run ID 映射到计数、链头、算法与时间戳的 JSON 映射文件。将其传给门禁可发现账本被整体替换或截断；只读校验会拒绝过期锚点，续跑或显式修复命令可恢复合法的单事件缺口。
- **隔离边界**要求密钥文件（`chmod 600`）、外部锚点、Jev 凭据与账本均位于不可信子 worktree 之外（运行器用 `--db`，报告与门禁用 `--state-db`）。同 UID 子进程仍可读取密钥或同时改写两份存储；硬隔离需要独立系统用户或容器隔离，禁止子进程访问这些文件与父进程。

## 修复循环与可选顾问（Jev）

两种模式默认均关闭。已弃用的 `--control-plane-mode` 仅控制 `--fix-loop-mode`。本地 `shadow` 只记录观测；`enforce` 对可修复故障最多重试 3 轮，遇到重复失败或重复 diff 即停止。命令静态检查只能拦截部分错误，无法隔离任意子进程。

通过 `--jev-mode shadow` 仅观测，或 `advisory` 允许升级告警与中断运行；需提供 `--jev-endpoint` 或 `JEV_BASE_URL`。`advisory` 还要求 `JEV_API_KEY` 或权限为 `0600` 的 `--jev-env-file`。客户端只发送有界摘要，绝不发送命令原文或代码 diff，也无权批准候选、重试构建或跳过门禁。网络异常默认升级处理，除非指定 `--jev-on-error local_fallback`。

运行 `python3 scripts/harness_distill.py --db PATH --min-hits 3 --max-rules 30` 可回放已记录模式；可选 `--policy PATH` 传入包含 `gate`、`pattern`、`action` 的现有 `rules`。输出的 JSON 报告会统计观测与缓存命中、剔除矛盾结论，并将现有规则计入预算。所有提议均需人工审核，命令本身不修改任何策略文件。
