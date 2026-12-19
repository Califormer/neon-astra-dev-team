# 阶段契约、自动路由与验收标准

[English](stage-contracts.md) | 简体中文

`scripts/workflow_runner.py` 会调用 `na_core` 给仓库加锁，把各阶段检查点记进 `.neon-astra/state.db`（SQLite WAL），再在独立的 Git worktree 里集成提交。路由用 `scripts/verify_workflow_gate.py --route`，阶段门禁校验用 `--stage <design|module|optimization|release> --manifest <file> [--repo-root <path>]`。

## v5.1.1 准入与恢复规则（Schema 5.0）

v5 契约把 `--builder-adapter` 和 `--reviewer-adapter` 拆开配置，TOML 里对应 `builder_adapter` 和 `reviewer_adapter`。两个都不传时，沿用原来的命令选择方式。任务内容用 `--query` 传入，比如 `--builder-adapter claude --reviewer-adapter gemini --query 'Fix the parser' --test-cmd 'python3 -m unittest'`。跑之前先配好本地 CLI 登录和工具权限。构建方必须自己提交代码，注意有些提供商的编辑模式仍可能拦截 Git 命令。

| 适配器 | stdout 上的评审证据 | 身份与可信度 |
| --- | --- | --- |
| `codex` | 直接 `exec` JSONL 流里最后一条完整的助手回复 | 只有匹配操作者设置的 pin 且会话有效时才算已验证（verified） |
| `claude` | 正常结束的 Claude Code 最终结果 | 有上报时记录模型和会话，算未验证（unverified） |
| `gemini` | headless 响应，或最终助手增量输出加成功状态 | 可选 init 标记，未验证；缺的字段保持 unknown |
| `shell` | 命令输出的裁决内容（含结构化 JSON） | 自报标记，或无 |

内置评审器默认要求在最后一条助手消息中返回 JSON 对象。Shell 评审器可写入标准输出。支持原始 JSON 或带 `json` 标记的代码块。通过 `--require-structured-verdict` 或 TOML 中的 `require_structured_verdict = true` 强制要求全部四个字段。默认仍兼容 `PASS` 等纯文本。续跑沿用已保存的设置，禁止更改。

```json
{"verdict":"PASS","reason_codes":[],"findings":[],"summary":"检查通过"}
```

默认只有 `PASS` 可以放行，`BLOCKED`、`REJECTED` 或 `FAIL` 均优先拦截。如需按严重度放行低级别发现（例如仅记录 `medium` 而不挡合并），可通过 `--review-block-severity {any,low,medium,high}` 或 TOML 中的 `review_block_severity` 配置（默认 `any`，续跑锁定不可改）。未知或缺失的 `severity`、空 `findings` 以及 `REJECTED`/`FAIL` 一律失败关闭。当策略覆盖了评审器的 `BLOCKED` 时，原始 `BLOCKED` 裁决完整保存在 `.neon-astra/review-verdict-<run_id>.json`，同时 `REVIEW` 的 `STEP_END` 审计事件会记录 `review_policy_override: true`、原裁决与全部被放行的发现。

只有 `shell` 接受对应的 `--dev-cmd` 或 `--review-cmd`；只有 `codex` 接受对应的 `--codex-dev-prompt` 或 `--codex-review-prompt`（会覆盖默认生成的提示词）。兜底命令（fallback）保持原来的命令语义。工具输出和 stderr 都不能用来放行评审。

升级时 Schema 5.0 不变。续跑（resume）必须沿用同一套 formula、配置、适配器选择、任务和兜底链。如果还有没跑完的回滚，运行器会先核对引用归属再恢复，并且不依赖之前绑定的验证沙箱就能把回滚收尾。要是目标分支已经被外部往前推了，就停下来交给操作者处理。详细记录见[兼容性与验证矩阵](../docs/validation/compatibility-matrix.zh-CN.md)。

Formula Schema `5.0` 只接受边和谓词都校验通过的有界图。配置按这个顺序叠加：formula 默认值 → 显式配置和 preset → CLI 参数。续跑会绑定图和 formula 的摘要；显式选了适配器的运行，还会把两端选择器、实际生效命令、Codex 参数、pin 和兜底链一并记入审计。旧运行保留原来的命令指纹。

Claude 走 print 模式加 verbose stream JSON，只有成功结束的最终结果才算有效文本。Gemini 走 headless stream JSON，碰到工具或用户边界就会丢掉前面的增量片段。缺终止结果、JSON 损坏、会话冲突或 stdout 截断，一律直接判失败（fail-closed）。Claude 的输入统计含缓存读取和创建；Gemini 的汇总取上报总量和按模型累计值里更大的那个。提供商没报费用时，没法强制卡费用上限。两个适配器都在宿主机当前用户下本地跑，靠各自的权限机制约束，都不满足已验证来源（verified provenance）。

直接调 Codex 要求 JSONL 事件流合法、会话前后一致。只有 stdout 上最后一条完整的 `agent_message` 能批准评审；工具事件、诊断日志和 stderr 都不算。任一输出流里出现明确拒绝，都会直接否决。Shell 的执行者标记只是自报信息。核心层负责把已验证会话绑到固定的可执行文件和配置模型上，检查构建者和评审者是否独立，并按实测耗时卡超时和预算（提供商自己报的耗时只作参考）。适配器不能代替人工做 TTY 审批，也不能改 Git 引用。

- `workflow_runner.py init [--output PATH] [--force]` 用来生成初始配置模板。只有显式传了 `--config PATH` 才会覆盖 formula 默认值，CLI 参数优先级最高。
- `--doctor [--json]` 会对运行时、存储和后端检查输出 `PASS`、`WARN`、`FAIL` 或 `UNKNOWN`。INIT 和 RESUME 如果在 worktree、Git common 目录、实际解析的 DB 或外部 anchor 路径上查出网络文件系统，会直接拒绝，除非显式传 `--allow-network-fs`。
- INIT 只解析一次 `--sandbox-backend auto`，顺序是 Bubblewrap > 配好的 Docker > local。构造后端前，先把具体档位、`require_sandbox`、`allow_network_fs` 和 `sandbox_posture` 写进 `policy_json`。`sandbox_posture` 会记下 `requested`、`resolved`、`verification`、`agent_inference`、`shell_commands` 和 `selection_reason`。
- `--require-sandbox` 在没有可隔离 LINT、TEST、QA 和 deploy-check 的环境时会直接报错。Bubblewrap 和 Docker 只隔离验证阶段，Shell BUILD/REVIEW 和模型推理不在这个边界里。RESUME 只核对账本里锁定的后端，不会重新选型降级；待收尾的回滚不用起后端也能完成。
- `workflow_report.py backup --db DB --output COPY --verify` 走 SQLite 在线备份 API。用了 HMAC 要传原密钥文件；想同步备份 anchor 就加 `--anchor-path PATH [--anchor-output COPY]`，会按锁协同导出。落盘前先做完整性和审计链校验，单个文件各自原子替换，绝不回滚在线 anchor。

## 设计与发布决策

1. Neon（High）起草 `DESIGN.md`，写清约束、文件归属和可测的验收标准。
2. Astra（High）只读审计，挑出缺口并提更严的约束，不改草稿。
3. Neon（High）解决阻塞项，定稿并锁定 `DESIGN.md`。要解锁重改必须经过批准。

评审看的是 `NA_CANDIDATE_SHA` 对应的集成提交。普通改动只让 Neon（High）看；核心改动或复杂重构让 Neon（High）和 Astra（Xhigh）并行只读评审，等两份报告都出来再合并结论，给出唯一裁决。

REVIEW 阶段会拿到 `NA_VERIFICATION_EVIDENCE_PATH`：优先指向 TEST 回执，关了 TEST 就依次退到 QA、LINT；如果完全没配验证，这个值就是空的。每跑完一项检查，运行器会在候选 worktree 外面写一份 `.neon-astra/verification-<run_id>-<stage>.json`，记下阶段名、run ID、base/candidate SHA、命令 SHA-256、退出码、是否通过和时间戳。评审侧应当拿它和 `NA_RUN_ID`、`NA_BASE_SHA`、`NA_CANDIDATE_SHA` 对一下。[参考评审脚本](../examples/review_gate.py)会拒掉缺失或过期的回执。注意：同用户进程依然改得了这些文件。

**没阻塞就放行（Ship unless blocking）。** 只有 BLOCKING 问题能拦住合入，且必须写明正确性缺陷、数据安全风险或主路径回归的触发条件和影响。代码风格和细节建议算 NON-BLOCKING，可以直接合入。还有未解决阻塞项就输出 `BLOCKED`，否则输出 `PASS`。必选测试挂了、缺明确肯定的裁决，或者漏了必选评审，依然会拦住晋升。

Codex CLI 和 tool-library 能力按需挂载，单次最多挂 3 个 MCP，用完就卸。本地合入不等于授权发布，默认绝不自动 push 或上生产，两件事都必须显式批准。

## 运行器配置

用 `--formula feature`、`--formula bugfix`、`--formula refactor`、`--formula evolve` 或 `--formula ./team.toml` 给工作流设默认值。内置模板会设好标准模式、超时和迭代上限，项目命令另行传入。`--config` 和它的 `--preset` 覆盖 formula 默认值，显式 CLI 参数最终生效。

新跑任务时，`--sync-main` 会先从 `origin` 拉取基线分支再记起始 SHA。它要求工作区干净，且只认 fast-forward；本地分支已经领先就保持原样；一旦分叉就直接停掉，不动分支。这项默认关闭，续跑或没有 `origin` 时也会跳过。TOML 里可写 `sync_main = true`，用 `--no-sync-main` 关掉。

可选的 `--clarify-cmd` 跑在 DESIGN 或 BASELINE 前面，运行在 `pre_merge_sha` 的干净游离 worktree 里，不能改工作区。非零退出会拦住设计阶段并记下失败的 CLARIFY 检查点，重试得重新传这条命令。`--clarify-contract PATH` 单独收一个非空常规文件（拒掉符号链接），把它的 SHA-256 锁进策略；各阶段通过 `NA_CLARIFY_CONTRACT` 拿绝对路径、`NA_CLARIFY_SHA256` 拿摘要，续跑时会再核对一次。

失败、回滚和熔断每次都会往 `.neon-astra/lessons.jsonl` 追加一行 JSON（带时间、run ID、状态、阶段、错误、模式和候选 SHA）。启动时只要存在常规 lessons 文件，子命令就会收到 `NA_LESSONS_PATH`；运行器拒绝穿过符号链接写文件。`workflow_mount.py unmount --purge-state` 会把 lessons 和其他本地状态一起清掉。

需要晋升的运行（含续跑）必须传 `--test-cmd`，只有加了 `--allow-untested-promote` 才允许不测直接晋升。集成后，TEST 和可选的 `--qa-cmd` 按顺序在 `NA_CANDIDATE_SHA` 上跑完，才进独立 REVIEW。每条命令都必须退出码为 0 且不改候选提交。Dry run 永远不会晋升。

DONE 阶段会写 `.neon-astra/pr-evidence-<run_id>.md`，想换路径就传 `--pr-evidence <path>`。`workflow_mount.py unmount --purge-state` 会删掉默认报告和账本。要把 manifest 和账本对账，给 `verify_workflow_gate.py` 传 `--state-db <path> --run-id <id>`，或者把 `state_db` 和 `run_id` 写进 manifest。通过且没跳过的 TEST 必须对上这次运行的候选提交以及 manifest 里的 `candidate_sha`。

`python3 scripts/workflow_runner.py --config workflow.toml --preset ci --max-tokens 8000` 只有在显式指定时才读 TOML。配置键名用下划线版的 CLI 参数名，多个 `--module` 写成 `modules` 数组。优先级从低到高：`[defaults]` → 选中的 `[presets.NAME]` → 顶层选项 → `[overlay]` → 显式 CLI 参数。CLI 传的模块会整组替换配置列表；要把设为 `true` 的项关掉，用 `--no-keep-worktrees` 或 `--no-allow-noop-stages`。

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

操作者在启动任何子阶段前，先声明好各模块能改的路径，比如：

```bash
--module api --module-claim api=src/api/ --module-claim api=tests/test_api.py --enforce-claims
```

JSON 写法是 `{"module_claims":{"api":["src/api/","tests/test_api.py"]}}`。不可信子阶段绝不能直接写 `state.db`；BUILD 期间改路径声明会触发防篡改封条。操作者可以用 `workflow_report.py claims --state-db PATH --run-id ID --json` 查归属，并用 `notice` / `notices` 传接口变更通知。路径和通知内容里不要放密钥。

跨模块改动一律算失败。开了 `--enforce-claims` 后，每个改到的路径都必须落在该模块声明范围内。BUILD 和 REVIEW 可以输出 `ACTOR_MODEL` 和 `ACTOR_SESSION_ID` 自报身份；运行器会拦住自审，加 `--require-distinct-reviewer` 还会拒掉匿名评审。

## 恢复与故障切换

续跑时，运行器会先核验受管的 BUILD 和集成 worktree 身份，再中止半途断掉的 merge、rebase 或 cherry-pick。每个自愈的 worktree 都会记一条 `GIT_SELF_HEALED`，写明中止了什么操作；但无关的脏文件照样会拦住复用。

配了 `--fallback-dev-cmd` 或 `--fallback-review-cmd`（TOML 是 `fallback_dev_cmd` 和 `fallback_review_cmd`）后，主命令非零退出或单步超时时允许换备选重试一次。运行器会记 `STAGE_FAILOVER`，带上主命令用量和退出信息。主备命令都算进迭代、时间和用量限额；续跑要复用检查点时，必须传同一对命令。

- BUILD 只有在受管分支还停在构建基线时才能重试；重跑前会清掉该模块 worktree 里没提交的改动和未跟踪文件（含被忽略文件），已经提交的会留着。
- REVIEW 只有在候选提交没变且没人明确否决时才能重试。只要评审给了 `BLOCKED` 这类否决，就算命令同时报错也会拦住晋升；退出码为 0 但没给肯定裁决同样过不了门禁。备选评审必须独立过完所有同样的检查。

## 报告与人工接管

`python3 scripts/workflow_report.py status --state-db .neon-astra/state.db` 看最近一次运行的检查点、用量和最近 20 条审计事件，查指定任务加 `--run-id ID`。加 `--json --watch --interval 2 --max-polls 10` 每次轮询吐一行 JSON，跟到任务结束或到达次数上限。`html --state-db .neon-astra/state.db --out report.html` 导出一份带完整审计链的离线 HTML 报告。

人工接管用 `pause`、`take-over --owner NAME` 或 `resume`，配合 `--state-db PATH --run-id ID` 和可选的 `--reason TEXT`。正在跑的命令会跑完并落检查点，运行器在阶段边界停住，晋升前也会再查一次状态。`resume` 记下 `RESUMABLE` 后，用原命令加 `--resume ID` 接着跑就行。

`workflow_runner.py --max-iterations N` 限制跨重试和续跑的非缓存阶段启动次数。每个模块构建单独算，每次重新集成算一次；跳过的命令和命中缓存不扣次数。超限记 `TRIPPED_MAX_ITERATIONS` 并以退出码 `3` 退出。续跑时可以调大上限或传 `0` 关掉；新运行默认不限制。

## 自动路由（`--route`）

```bash
python3 scripts/verify_workflow_gate.py --route \
  --task-kind <docs|config|feature|refactor|bugfix|algorithm|optimization> \
  --module-count <N> --risk <low|medium|high> [--disjoint] [--has-dod] [--optimize]
```

- **模式（Mode）**：`--optimize` 或 `task_kind=optimization` 走 `optimization_loop`；`module_count>=2` 且带 `--disjoint` 走 `ultra`；`--has-dod` 且是代码任务走 `persistent`；其他走 `standard`。
- **开发档位（Dev Tier）**：非 `optimization_loop` 下的 `docs|config` 用 `medium`；`algorithm` 加 `high` 风险用 `max`；`persistent` 模式用 `persistent`；其余用 `high`（包括 `optimization_loop` 第 1–2 轮）。
- **请求 Astra 评审时的档位**：`algorithm` 加 `high` 风险用 `max`；`ultra` 加 `high` 风险用 `ultra`；其余用 `xhigh`（优化循环第 3 轮）。
- **红队检查（Red-Team）**：`ultra`、`optimization_loop` 或 `high` 风险时为 `true`。
- **运行器映射**：`--route` 会给出可直接喂给 `workflow_runner.py` 的 `runner_mode`（`optimization_loop` | `standard`）和 `runner_codex_tier`（`persistent` 映射到 `high`）。

## Codex CLI（`gpt-6.3-astra`）调用参数（零 API Key）

| 角色 / 档位 | 已验证的 `codex exec` 参数（`codex-cli 0.177.x`，`stdin=DEVNULL`） |
| --- | --- |
| Build（`medium` / `high`） | `-m gpt-6.3-astra -c model_reasoning_effort=<tier> -C <wt> -s workspace-write --ephemeral --approve-for-me --json` |
| Review（`xhigh`） | `-m gpt-6.3-astra -c model_reasoning_effort=xhigh -C <integ_wt> -s read-only --ephemeral -c 'approval_policy="never"' --json` |

## 门禁 Schema

独立发布 manifest 校验器要求两轮评审，给双评审流程用；普通改动走运行器自带的单次肯定评审门禁；优化循环继续按独立的 R3 契约来。

- **Design（`stage1_design.json`）**：`stage: "design"`，`architect_model` 和 `design_reviewer_model` 不能相同，`design_doc_path` 非空，`design_review_verdict: "APPROVED"`，`open_blockers: 0`，`requirements_locked: true`。
- **Module（`stage2_module.json`）**：`stage: "module"`，`module_name`，`worktree_isolated: true`，`worktree_path`（`.git` 为 `gitdir:` 指针），`developer_model` 和 `module_acceptor_model` 不能相同，`allowed_files` / `modified_files` 非空（传 `--repo-root` 时会拿真实 `git diff` + `git status` 含删除和重命名路径去比对 `allowed_files`），`test_command`，`test_exit_code: 0`，`skipped_tests: 0`，`evidence_output`。`Persistent` 模式补 `completion_criteria`、`independent_quality_audit_passed: true`、`no_unapproved_spend_or_publish: true`；`Ultra` 模式补无冲突的 `peer_worktrees`。
- **Optimization（`stage_optimization.json`）**：`stage: "optimization"`，`worktree_isolated: true`，`worktree_path`，`baseline_recorded: true`，`baseline_test_exit_code: 0`，`1 <= rounds_completed <= 3`，`max_rounds: 3`，`auto_stopped: true`，各轮 `round_commits` 互不重复（传 `--repo-root` 时会核对真实 Git 历史），独立 R3（`round3_reviewer_model != round1_2_developer_model`，或者同时传了且不等的 `developer_session_id` 与 `round3_session_id` 且 `round3_reasoning_tier` 为 `xhigh` / `max`），`tests_deleted: 0`，`skipped_tests: 0`，`final_test_exit_code: 0`，改了 UI（`ui_changed`）则要求 `browser_test_exit_code: 0`，`report_sections_complete: true`，`report_path` 非空。
- **Release（`stage3_release.json`）**：`stage: "release"`，`round1_acceptor_model`（Neon）!= `developer_model`（Astra），独立 R2（`round2_reviewer_model != developer_model`，或者同时传了且不等的 `developer_session_id` 与 `round2_session_id` 且 `round2_reasoning_tier` 属于 `xhigh` / `max` / `ultra` 同时 `round1 != round2`），`round1_verdict: "PASS"`，`round2_verdict: "PASS"`，`test_exit_code: 0`，`skipped_tests: 0`，`deploy_check_exit_code: 0`，`unresolved_blockers: 0`，`fix_rounds_used <= min(max_fix_rounds, 3)`，`release_tag`，`release_notes_path`。
- **能力发现（可选）**：`capability_discovery: {selected_mcp_count <= 3, secrets_on_disk: false}`。

## 生产验收标准（`workflow_runner.py`）

退出码：`0` DONE | `1` FAILED/LOCKED | `2` USAGE | `3` CIRCUIT_BREAKER | `4` `BLOCKED_MERGE_CONFLICT` | `5` `ROLLED_BACK`。

1. **SQLite WAL + 仓库锁**：阶段状态、用量和审计事件在同一事务里原子写入 `.neon-astra/state.db`；排他 `flock` 拦住并发运行。
2. **并行 Worktree 与原子集成**：各模块在并行 worktree 里开发（必须干净提交，有未提交改动就直接报错并保留现场），最后在专用 `_integrate` worktree 里合并；一旦冲突，目标分支原封不动。
3. **集成评审与裁决门禁**：评审在 `_integrate` 里对着 `NA_CANDIDATE_SHA` 跑；就算退出码是 `0`，只要输出带 `BLOCKED` / `REJECTED` / `FAIL` 照样拒批。
4. **防篡改续跑**：检查点绑定 `cmd_fingerprint`、`input_sha`、`commit_sha` 和 `stdout_sha256`，同时保留 `original_limits` 和记入审计的 `--resume` 限额覆盖；已经进 `DONE` / `ROLLED_BACK` 的任务不能续跑。
5. **进程组熔断与 CAS 回滚**：用 `start_new_session=True` + `os.killpg` 清掉整棵子进程树；累计墙钟时间和事后 token/费用检查覆盖含 `deploy_check` 在内的所有阶段；靠原子 `git update-ref` CAS 推进或回滚，不会动到其他无关的本地工作区。

## OpenEvolve 集成（`--formula evolve`）

做带评分函数的算法、内核、启发式规则或提示词演进时，先用 `verify_workflow_gate.py --route --task-kind algorithm --evolve` 路由（零 Key 交互式 Ask-Tell 演进用 `--interactive-evolve` 配 `openevolve-step`），再把 `--formula evolve` 和 `scripts/evolve_adapter.py` 接起来：

```bash
python3 scripts/workflow_runner.py --repo <repo> --formula evolve --module kernel \
  --design-cmd "python3 scripts/evolve_adapter.py baseline --program kernel.py --evaluator evaluator.py" \
  --dev-cmd "python3 scripts/evolve_adapter.py run --program kernel.py --evaluator evaluator.py --profile daily --iterations 20 --commit" \
  --test-cmd "python3 -m unittest discover -s tests" \
  --qa-cmd "python3 scripts/evolve_adapter.py verify --program kernel.py --evaluator evaluator.py" \
  --review-cmd "<独立的 Neon/Astra 只读防作弊评审命令>"
```

- `baseline` 检查 `EVOLVE-BLOCK-START` / `EVOLVE-BLOCK-END` 标记是否成对、算出种子程序的有限 `combined_score`，并把 `evaluator.py` 的 SHA-256 锁进 `<repo>/.neon-astra/evolve-state.json`。
- `run` 调用 `openevolve-run`（自动找 `PATH` 和 `~/.local/bin`），拿锁定的评估器独立复测最佳候选；没提升就直接拒绝且不动 `--program`，带 `--commit` 时只提交 `--program`。
- `verify` 在 QA 阶段只读运行，确认 `evaluator.py` 没被改动且集成候选严格优于基线。晋升后 `.neon-astra/pr-evidence-<run_id>.md` 会自动记下基线到最优分的涨幅。

## 信任边界

- **路径声明（Claims）**按路径段边界匹配精确文件和目录前缀。Git 的 `core.ignorecase` 决定重叠检查和提交 diff 的大小写规则（含重命名两端）。绝对路径、通配符、路径穿越，以及任何大小写形式的 `.git` 路径段都算非法。
- **执行者身份证据**来自直接 `codex exec --json` 调用，运行器会记下解析后的可执行文件路径和 SHA-256。没配 pin 的 Codex 就算装在系统目录里，也只给 `unverified_cli_json`。要在 `--require-verified-provenance` 下拿到 `verified_cli_json`，必须显式传 `--trusted-codex-bin PATH` 或 `--trusted-codex-sha256 HEX`（或对应配置）；两个都设就必须同时对上。路径 pin 信任该路径下的二进制替换，不可变构建建议优先用摘要 pin。Pin 只管可信度判定，不管命令有没有执行权限。
- **严格校验**覆盖每个 BUILD 模块和 REVIEW。运行器和门禁（配 `--state-db PATH --run-id ID`）都要传 `--require-verified-provenance`。模型通过 `-m`、`--model` 或 `-c model=...` 标明；没传就回退读 `$CODEX_HOME/config.toml` 或 `~/.codex/config.toml` 的顶层模型配置。这个模型标签只反映操作者配置，`codex exec --json` 并不对它做密码学背书。Codex CLI 0.177.4 在 `thread.started` 里报线程 ID，只有 `thread.started`、`session.started`、`turn.completed` 和 `response.completed` 算 JSONL 身份证据，自定义 stdout 一律算未验证。
- **账本完整性**在运行期间护住 runs 列、检查点、claims 和审计事件。首次可写打开会把旧账本按 SHA-256 迁移；门禁会逐条核对哈希链以及每次运行的计数和链头，但进程退出后没法防住任意检查点或策略列的篡改。
- **带密钥审计**用 `--audit-hmac-key-file PATH`（或 `NA_AUDIT_HMAC_KEY_FILE`）给新运行开 HMAC-SHA256。密钥文件权限必须正好是 `0600`，至少 32 字节随机内容，整个非空文件（含末尾换行）都是密钥。没配密钥就退回 SHA-256。续跑、报告交接命令和门禁校验必须传同一套参数；缺密钥或密钥不对，签名链校验就会失败。
- **外部锚点（External anchors）**靠 `--audit-anchor-file PATH` 开启。每次 SQLite 提交后，运行器都会原子替换一份把 run ID 映射到计数、链头、算法和时间戳的 JSON 文件。把它传给门禁，就能查出账本有没有被整份换掉或截断；只读检查会拒掉过期锚点，续跑或显式修复命令可以补回合法的单事件缺口。
- **隔离边界**要求密钥文件（`chmod 600`）、外部锚点、Jev 凭据和账本都放在不可信子 worktree 外面（运行器传 `--db`，报告和门禁传 `--state-db`）。同 UID 子进程照样能读密钥或把两份存储一起改掉；真要防恶意代码，得靠独立系统用户或容器隔离，不让子进程碰这些文件和父进程。

## 修复循环与可选顾问（Jev）

两个功能默认都关着。弃用的 `--control-plane-mode` 只管 `--fix-loop-mode`。本地 `shadow` 只记观察结果；`enforce` 对可修的失败最多试 3 轮，遇到重复报错或重复 diff 就停。命令静态检查只能拦一部分低级错误，隔离不了子进程。

`--jev-mode shadow` 只做观测，`advisory` 允许升级告警和中断任务；需要配 `--jev-endpoint` 或 `JEV_BASE_URL`。开 `advisory` 还得给 `JEV_API_KEY` 或 `0600` 权限的 `--jev-env-file`。客户端只发有界摘要，绝不传命令原文和代码 diff，也无权批候选、重试构建或跳过门禁。网络不通默认走升级处理，除非选了 `--jev-on-error local_fallback`。

跑 `python3 scripts/harness_distill.py --db PATH --min-hits 3 --max-rules 30` 可以回放所有记录过的模式；加 `--policy PATH` 能带入已有的 `rules`（含 `gate`、`pattern`、`action`）。输出的 JSON 报告会统计观测和缓存命中、筛掉互相矛盾的结论，并把已有规则算进配额。所有建议都要人工拍板，命令本身不动任何策略文件。
