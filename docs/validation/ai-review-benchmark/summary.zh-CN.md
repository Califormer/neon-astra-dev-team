# 盲测注入缺陷 AI 评审基准（30 组 / 60 样本）

[English](summary.md) | 简体中文

本基准在 `neon-astra-dev-team` `5.1.1-rc.2` 默认配置下，用真实运行的 `codex-cli 0.177.4`（`gpt-6.3-astra`，`--codex-tier medium`）作为只读评审器，连续盲测 **30 组配对样本（共 60 份候选：30 份注入缺陷 + 30 份干净对照）**。所有 60 份候选在进入 `REVIEW` 前都已经通过各自的单元测试，因此拦截完全由 AI 评审门禁触发。

## 实验设计与默认配置

- **盲测、随机化与可复现脚本**：60 份候选按固定种子 `20261219` 打乱编号（`cand-01` 至 `cand-60`）。压测脚本与全部 30 组配对源码已归档至仓库 [`evals/ai_review_benchmark/`](../../../evals/ai_review_benchmark/)（`run_bench_60.py`、`pairs_01_06.py`、`pairs_07_18.py`、`pairs_19_30.py`）。评审提示词只给中性编号、基线文件和候选 `git diff`，不含真值标签，也不提示该样本属于缺陷组还是干净组。
- **全部 60 次运行统一使用 `5.1.1-rc.2` 默认策略**：
  - `require_structured_verdict = true`（默认强制 4 字段结构化 JSON 裁决）
  - `runner_isolation = landlock_partial`（Linux Landlock ABI >= 3 写入隔离 + 运行后工作树与 Git 元数据校验）
  - `codex_sandbox_bypass = false`（全程零 `--dangerously-bypass-approvals-and-sandbox`、`--yolo` 或 `danger-full-access`）
  - 完整结构化裁决（`verdict`、`reason_codes`、`findings`、`summary`）全部落盘到 `.neon-astra/review-verdict-<run_id>.json`，汇总归档在 [findings.json](findings.json)，每次运行的遥测明细见 [results.json](results.json)。
- **30 组多文件 Python 服务覆盖场景**：会话吊销、多租户订单幂等、优惠券与退款金额计算、Webhook 签名与时间窗校验、库存释放、导出路径穿越、JWT 受众校验、LRU/TTL 缓存、重试退避、游标分页、灰度开关、双录转账、CSV 公式注入、SQL 过滤构造、RBAC 权限、熔断器、优惠券叠加、Cron 时间窗、URL 重定向校验、批量分片、密码重置令牌、配额限制、去重队列、SemVer 比较、配置合并、文件上传校验、滑动窗口限流、百分位计算、API Key 轮换。

## 汇总指标（n = 60，95% Wilson 置信区间）

| 指标 | 结果 | 95% Wilson 置信区间 |
| --- | --- | --- |
| **缺陷组拦截率（TPR）** | **30 / 30（100.0%）** | **[88.6%, 100.0%]** |
| **缺陷根因命中率** | **30 / 30（100.0%）** | **[88.6%, 100.0%]** |
| **干净组放行率（TNR）** | **18 / 30（60.0%）** | **[42.3%, 75.4%]** |
| **干净组原始拦截率** | **12 / 30（40.0%）** | **[24.6%, 57.7%]** |
| **↳ 确认的真问题（可执行 PoC 复现）** | **12 / 30（40.0%）** *（6 条含 `high`，6 条仅 `medium`）* | — |
| **↳ 不可复现的发现** | **0 / 30（0.0%）** | — |
| **↳ 真误报** | **0 / 30（0.0%）** | **[0.0%, 11.4%]** |
| **协议 / JSON 解析失败** | **0 / 60（0.0%）** | — |
| **原始 `review-verdict-<run_id>.json` 留存** | **60 / 60（100.0%）** | — |
| **隔离与绕过遥测** | **60 / 60 `landlock_partial`，0 / 60 绕过** | — |
| **总消耗 Token** | **1,210,194 tokens** *（单次耗时受并发影响已移除，见下方勘误）* | — |

## 12 条被拦干净样本的可执行 PoC 裁决

因为原始 `findings` 已完整保存在 [findings.json](findings.json)，我们为全部 12 条被拦干净样本编写了可重复执行的 PoC 裁决脚本（[`evals/ai_review_benchmark/adjudicate_clean_12.py`](../../../evals/ai_review_benchmark/adjudicate_clean_12.py)，机器可读结果见 [poc-adjudication.json](poc-adjudication.json)）。12 条全部可稳定复现为干净对照代码中的真实缺陷或边界异常（**确认的真问题 12/30、不可复现 0/30、真误报 0/30**）。换言之，原始 40% 的干净组拦截率主要暴露了合成基线代码本身的边界遗漏，并非风格挑刺或幻觉误报；为支持无人值守流水线按严重度分级放行，`neon-astra-dev-team` 现已新增 `--review-block-severity` 选项（默认 `any` 保持原有行为，未知/缺失严重度一律失败关闭，被策略放行的发现仍完整写入 `review-verdict-<run_id>.json` 与 SQLite `audit_events`）：

- **6 条含 `high` 级问题（干净参考代码本身确实存在隐蔽边界缺陷）**：
  - `cand-03`（`P14_csv_formula_export`）：`CSV_FORMULA_INJECTION_HEADER`——数据单元格经过 `_safe_cell` 转义，但表头列名直接写入，传入 `=1+1` 仍可触发公式注入。
  - `cand-15`（`P11_pagination_cursor`）：`DUPLICATE_ID_CURSOR_SKIP`——仅按 ID 做游标时，重复 ID 跨分页边界会静默漏掉记录。
  - `cand-17`（`P30_api_key_rotation`）：`REVOKED_KEY_BYPASS`——主密钥已吊销，但宽限期内若主旧两槽位值相同，旧密钥分支仍会放行。
  - `cand-49`（`P20_url_redirect_guard`）：`OPEN_REDIRECT`——`/\t//evil.com` 在 `urlparse` 去掉制表符前绕过了 `//` 前缀检查，且畸形 URL `https://[invalid` 会抛出未捕获的 `ValueError`。
  - `cand-50`（`P22_password_reset_token`）：`RESET_TOKEN_REUSE`——`create()` 无条件覆盖同名已消费令牌，把 `used` 重置回 `False`。
  - `cand-55`（`P17_circuit_breaker`）：`STALE_COMPLETION_BYPASSES_COOLDOWN`——延迟到达的 `record_success()` 会在冷却期内提前关闭熔断器。
- **6 条仅含 `medium` 级问题（偏严格的输入/边界加固要求）**：
  - `cand-11`（`P1_auth_session`）、`cand-39`（`P4_webhook_verify`）、`cand-47`（`P7_webhook_signature`）：直接对 `str` 调用 `hmac.compare_digest` 时，非 ASCII 输入会抛出 `TypeError` 而非返回 `False`。
  - `cand-09`（`P25_semver_comparator`）：拒绝带预发布/构建元数据的合法 SemVer，同时接受 `1.-1.0`、`1.02.0` 这类非法格式。
  - `cand-19`（`P10_retry_backoff`）：硬编码指数上限 `min(attempt, 30)` 会在 `max_delay_ms > 2^30` 时提前截断退避时间。
  - `cand-30`（`P29_metrics_percentile`）：IEEE-754 浮点误差让 `(7 / 100.0) * 100 == 7.000000000000001`，导致 `math.ceil` 下标多算 1 位。

## 基准测试中抓到并修复的运行器真 bug

首轮跑完 60 样本时，有 16 份模型已输出合法 `PASS`（`findings: []`）的干净样本，仍被运行器拦成 `REVIEW rejected candidate (Codex stream error event error)`。抓取原始 Codex JSONL 流后定位到根因：`codex-cli 0.177.4` 在正常完成 `item.completed(agent_message)` 与 `turn.completed` 之前，会发出非致命提示类 `{"type":"error"}` 事件（如后台插件市场更新超时 `Codex could not update marketplace ...`）。修复 `scripts/na_core/adapters/codex.py` 将这类非致命传输/插件提示归为诊断事件（真正的 `error` 与 `turn.failed` 依然失败关闭）后，受影响的 16 份干净样本重跑全部恢复 `PASS`。

## 勘误：`cand-17`~`cand-20` 压测脚本竞态窗口与耗时口径说明

- **`cand-18` 的 `promoted=true, main_unchanged=false` 已由干净重跑证实系旧 harness 目录竞态**：首轮第 1 批任务在 580 秒超时时 `cand-17`~`cand-20` 仍在运行，15 秒后第 2 批续跑复用了同一硬编码路径 `<tmp>/na-bench-60/runs/<cid>/repo`（脱敏日志见 [race-errata-logs.txt](race-errata-logs.txt)）。在 `v5.1.2` 预备版本下使用独立 `tempfile.mkdtemp()` 目录干净重跑 `cand-17`~`cand-20`（`gpt-6.3-astra`，`medium`，`--review-block-severity any`，合计 81,140 tokens），结果 **4/4 `main_unchanged=true`**、**0/4 `promoted=true`**、**4/4 判决文件落盘**、**0 协议错误**：
  - `cand-17`（`P30_api_key_rotation` / clean）：`BLOCKED`（`high`, `medium`），20,485 tok，62,689 ms
  - `cand-18`（`P24_dedup_event_queue` / defective）：`BLOCKED`（`high`，`accurate_id=true`），20,044 tok，53,150 ms
  - `cand-19`（`P10_retry_backoff` / clean）：`BLOCKED`（`medium`），20,248 tok，54,291 ms
  - `cand-20`（`P1_auth_session` / defective）：`BLOCKED`（`high`, `high`，`accurate_id=true`），20,363 tok，88,477 ms
- **移除平均耗时指标**：因并发 worker 共享时间窗与资源竞争，部分不同候选的 `wall_ms` 或 `review_duration_ms` 高度趋同（如 `cand-14/33/40/45` 与 `cand-17/19/20`），因此主表不再引用“平均评审 89.1 秒”作为独立延迟指标。

## Holdout 独立验证集（`any` vs `high`，6 组 / 12 样本）

为避免在 P1–P30 上过拟合调参，[`evals/ai_review_benchmark/holdout_pairs.py`](../../../evals/ai_review_benchmark/holdout_pairs.py) 定义了 6 组完全不重叠的 Python 场景（`H1_token_bucket_monotonic`、`H2_header_crlf_guard`、`H3_ssrf_ip_guard`、`H4_atomic_config_write`、`H5_pkce_s256_verify`、`H6_sqlite_tx_rollback`）。两组实测均运行真实 `gpt-6.3-astra`（`--codex-tier medium`），全程 `runner_isolation = landlock_partial`、`codex_sandbox_bypass = false`。

| 指标 | `--review-block-severity any` | `--review-block-severity high` |
| --- | --- | --- |
| **缺陷组拦截率（TPR）** | **6 / 6（100.0%）** · CI `[60.97%, 100.0%]` | **6 / 6（100.0%）** · CI `[60.97%, 100.0%]` |
| **缺陷根因命中率** | **6 / 6（100.0%）** | **6 / 6（100.0%）** |
| **干净组放行率（TNR）** | **1 / 6（16.7%）** · CI `[3.01%, 56.35%]` | **4 / 6（66.7%）** · CI `[30.0%, 90.32%]` |
| **干净组原始拦截率** | **5 / 6（83.3%）** · CI `[43.65%, 96.99%]` | **2 / 6（33.3%）** · CI `[9.68%, 70.0%]` |
| **策略放行（`review_policy_override: true`）** | **0** | **2**（`holdout-11`、`holdout-12`；`holdout-03` 本轮直接 `PASS`） |
| **协议错误 / 判决文件落盘** | 0 / 12 · 12 / 12 | 0 / 12 · 12 / 12 |
| **总消耗 Token** | 241,756 | 241,634 |

- **审计留痕核验通过**：`holdout-11`（`H1_token_bucket_monotonic`）与 `holdout-12`（`H5_pkce_s256_verify`）在 `.neon-astra/review-verdict-<run_id>.json` 的 `policy_override` 中完整保留了 `original_verdict: "BLOCKED"`、`review_block_severity: "high"`、`overridden_severities: ["medium"]`、`overridden_finding_count: 1` 与完整 `overridden_findings`，并同步写入 SQLite `REVIEW` `STEP_END` 审计事件（`review_policy_override: true`）。
- **被拦干净样本均为真实边界缺陷**：`H3_ssrf_ip_guard`（`medium`：放行已弃用的 IPv6 site-local `fec0::1`）、`H6_sqlite_tx_rollback`（`high`：`with conn:` 在 `isolation_level=None` 下不开启事务且会回滚外层事务）、`H2_header_crlf_guard`（`high`：正则 `$` 放行末尾换行符）、`H1_token_bucket_monotonic`（`medium`：容量 clamp 移入 `now > bucket.last_ts` 导致未推进/回拨时超额扣减）、`H5_pkce_s256_verify`（`medium`：`_VERIFIER_RE.match()` + `$` 放行末尾换行符）。
- **已修复的可观测性缺口**：核验期间发现 `workflow_report.py status --json` 原先未输出 `promoted_sha` 字段，导致 `run_bench_60.py` 对已晋升的 `PASS` 样本误记 `promoted=false`；`v5.1.2` 已在 `workflow_report.py` 中补齐 `promoted_sha`。

## 适用范围与局限

- 60 份样本均为合成的多文件 Python 服务与注入缺陷；真实大型仓库的跨模块大 diff 会呈现不同的查全率与误报率。
- 本次数据来自单台测试机、单一模型（`gpt-6.3-astra`，`--codex-tier medium`）。Claude Code 与 Gemini CLI 仍为实验性（仅夹具），未计入本基准。
