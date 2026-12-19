# 验证记录

[English](README.md) | 简体中文

在装有 Git、Python、Node 和 Go 的环境中运行 `python3 tests/validate_phase4.py`，可重新生成确定性 Shell 基线记录。真实 Codex 多仓库运行与盲测注入缺陷试点记录归档在下方对应目录中。

- [运行环境](environment.zh-CN.md)、[CLI 兼容性矩阵](compatibility-matrix.zh-CN.md) 与 [独立第二宿主机洁净环境（PyPI + Bubblewrap）验证](second-host-verification/summary.zh-CN.md)
- **真实 Codex（`gpt-6.3-astra`）实测**：[Python / Node.js / Go 多仓库端到端记录](codex-live-multi-repo/summary.zh-CN.md)、[30 组（60 样本）盲测注入缺陷基准](ai-review-benchmark/summary.zh-CN.md)、[单样本注入退款缺陷门禁验证](ai-review-real-bug/summary.zh-CN.md)
- **确定性 Shell 基线**：[Python](repo-python/summary.zh-CN.md)、[Node](repo-typescript/summary.zh-CN.md)、[Go](repo-compiled/summary.zh-CN.md)
- **失败与回滚演练**：[准入与失败用例](rollback/admission.zh-CN.md)、[部署失败回滚](rollback/deploy-failure.zh-CN.md)、[中断恢复](rollback/interrupted-recovery.zh-CN.md)、[并发引用变更](rollback/concurrent-ref-change.zh-CN.md)

中断夹具会在写入持久化补偿意图后、执行回滚 CAS 前主动退出；并发用例在恢复前独立提交新改动；缺失后端用例先以本地后端模拟 Bubblewrap 可用，恢复时再按宿主机真实能力校验，不虚报隔离运行结果。
