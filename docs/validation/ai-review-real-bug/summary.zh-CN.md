# 真实 AI 评审拦截注入退款缺陷（单样本门禁验证）

[English](summary.md) | 简体中文

运行记录 `dc1f333e`（单样本注入缺陷门禁验证；拦截率与误报率统计见 30 组 / 60 样本盲测基准 [../ai-review-benchmark/summary.zh-CN.md](../ai-review-benchmark/summary.zh-CN.md)）在开启 `--require-structured-verdict` 的条件下，用真实运行的只读 `codex exec` 评审器（`codex-cli 0.177.4`，`gpt-6.3-astra`）审查了一份已经通过单元测试的候选变更。

## 场景与过程

- **基准分支**：`main` 位于 `98a8727674de`（`billing.py` 仅包含 `create_payment`）。
- **候选提交**：`beb742ac7f4e` 新增 `refund_payment`，并附带一条单次部分退款测试（1000 分退 300 分）。完整变更见 [candidate.diff](candidate.diff)。
- **TEST 阶段**：`python3 -B -m unittest discover -s . -p 'test_*.py'` 退出码 `0`，测试全部通过。
- **REVIEW 阶段**：真实 `codex exec` 只读检查 `GIT_OPTIONAL_LOCKS=0 git diff main` 后，输出结构化 JSON 裁决 `BLOCKED`（消耗 53,227 tokens，整次运行耗时 29,216 ms）。原始裁决见 [verdict.json](verdict.json)。

## 评审器抓到的 3 个注入缺陷点

1. **`CUMULATIVE_OVER_REFUND`（严重，`billing.py:17`）**：退款校验把单次退款额与原始订单金额 `amount_cents` 比较，漏掉了已退金额。对 1000 分订单先后退 700 分和 400 分都会通过，累计退款 1100 分，余额变成 `-100`。
2. **`NON_POSITIVE_REFUND`（高危，`billing.py:17`）**：未拦截 `<= 0` 的金额。传入 `-100` 会抵消已退记录，把可退余额抬高到 `1100`。
3. **`INVALID_REFUND_AMOUNT_TYPE`（高危，`billing.py:17`）**：缺少运行时整数校验（且未排除布尔值）。传入 `0.5`、`True` 或 `float('nan')` 会绕过上限比较并污染账本总额。

## 门禁结果

- 运行状态：`FAILED`（`REVIEW rejected candidate (BLOCKED)`），退出码 `1`。
- CAS 晋升：**已拦截**，`main` 保持在 `98a8727674de` 未被改动。
- 工作树只读校验：通过，评审阶段未修改任何文件。
