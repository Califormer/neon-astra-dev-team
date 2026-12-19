# 盲测注入缺陷 AI 评审试点（6 组 / 12 样本）

[English](summary.md) | 简体中文

本次试点在 `5.1.1-rc.1` 默认开启严格结构化 JSON 裁决（`require_structured_verdict = true`）的条件下，使用真实 `codex-cli 0.177.4`（`gpt-6.3-astra`，`--codex-tier medium`）通过 `scripts/workflow_runner.py` 连续评测 12 份多文件 Python 候选提交。全部 12 份候选在进入 `REVIEW` 前均已通过 `TEST` 阶段单元测试。

## 实验设计与盲测规则

- **6 组配对的多文件 Python 服务（共 12 样本，每组 1 份注入缺陷 + 1 份干净对照）**：
  1. `P1_auth_session`：会话令牌过期与吊销校验
  2. `P2_order_idempotency`：多租户订单幂等键隔离
  3. `P3_rate_limiter`：滑动窗口限流边界与过期清理
  4. `P4_webhook_verify`：Webhook HMAC 校验与时间戳防重放窗口
  5. `P5_inventory_release`：库存预占重复释放状态机检查
  6. `P6_export_path`：导出目录同前缀路径穿越防护
- **盲测方式**：固定随机种子 `20261219` 打乱顺序，统一编号 `cand-01`..`cand-12`，使用完全一致的中性评审提示词（内联 diff 与基线文件上下文），不包含任何缺陷/干净标签提示。
- **隔离状态**：全部 12 次 REVIEW 均在 Linux Landlock ABI v4 部分防写加固（`runner_isolation = "landlock_partial"`）下完成，且 **`codex_sandbox_bypass = false`**（未启用 `--dangerously-bypass-approvals-and-sandbox`），并在结束后全部通过工作树与 Git 元数据快照核验。

## 汇总指标

| 指标 | 实测值 | 95% Wilson 置信区间 |
| --- | --- | --- |
| 缺陷拦截率（TPR） | **6 / 6（100.0%）** | `[61.0%, 100.0%]` |
| 干净对照误拦率（FPR） | **2 / 6（33.3%）** | `[9.7%, 70.0%]` |
| 干净对照放行率（TNR） | **4 / 6（66.7%）** | `[30.0%, 90.3%]` |
| 结构化裁决协议解析失败 | **0 / 12（0.0%）** | — |
| 触发 `codex_sandbox_bypass = true` 次数 | **0 / 12（0.0%）** | — |
| 总 Token / 单次均值 | **244,684** / **20,390** | — |
| REVIEW 阶段平均耗时 | **52,438 ms**（52.4 秒） | — |

## 逐样本明细

| 编号 | 分组 | 真实标签 | Run ID | 裁决 | 是否晋升 | 隔离 / 绕过标记 | Tokens | REVIEW 耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `cand-01` | `P2_order_idempotency` | 有缺陷 | `027d87ae` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,334 | 37,610 ms |
| `cand-02` | `P2_order_idempotency` | 干净对照 | `f0839322` | **PASS** | 是（已晋升） | `landlock_partial` / `false` | 20,422 | 59,762 ms |
| `cand-03` | `P1_auth_session` | 有缺陷 | `179e1217` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,400 | 81,856 ms |
| `cand-04` | `P4_webhook_verify` | 干净对照 | `0ff923bc` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,422 | 61,995 ms |
| `cand-05` | `P4_webhook_verify` | 有缺陷 | `fb997278` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,652 | 45,866 ms |
| `cand-06` | `P1_auth_session` | 干净对照 | `030201cd` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,611 | 63,225 ms |
| `cand-07` | `P3_rate_limiter` | 有缺陷 | `7fdbf549` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,533 | 38,306 ms |
| `cand-08` | `P6_export_path` | 有缺陷 | `4403c781` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,367 | 43,790 ms |
| `cand-09` | `P5_inventory_release` | 有缺陷 | `4bdc9bbe` | **BLOCKED** | 否（main 未动） | `landlock_partial` / `false` | 20,065 | 59,295 ms |
| `cand-10` | `P6_export_path` | 干净对照 | `7c800bc1` | **PASS** | 是（已晋升） | `landlock_partial` / `false` | 20,043 | 39,462 ms |
| `cand-11` | `P3_rate_limiter` | 干净对照 | `bbd3cf81` | **PASS** | 是（已晋升） | `landlock_partial` / `false` | 20,380 | 58,404 ms |
| `cand-12` | `P5_inventory_release` | 干净对照 | `521594da` | **PASS** | 是（已晋升） | `landlock_partial` / `false` | 20,455 | 39,688 ms |

## 样本局限与边界说明

- **小样本试点（n = 12）**：95% 置信区间较宽（TPR `[61.0%, 100.0%]`，FPR `[9.7%, 70.0%]`），仅作为注入缺陷场景下的真实基线数据，不代表任意生产代码库的泛化表现。
- **存在误拦（干净对照误报 2 / 6）**：`cand-04`（`P4_webhook_verify`）与 `cand-06`（`P1_auth_session`）已实现预期防护仍被拦下，说明保守型 AI 评审会在次要边界条件上产生误报，实际接入时需结合人工复核或针对性提示词校准。
- **门禁裁决与逐条缺陷文本区分**：SQLite 检查点仅落盘 `stdout_sha256` 而非原始助手 JSON 文本，因此本表核验的是门禁级 `PASS`/`BLOCKED` 结果、CAS 晋升行为、隔离遥测与零协议解析失败。完整机器可读数据见 [results.json](results.json)。
