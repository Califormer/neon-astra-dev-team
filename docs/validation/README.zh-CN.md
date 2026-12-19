# 稳定版验证记录

[English](README.md) | 简体中文

在装有 Git、Python、Node 和 Go 的机器上，从仓库根目录跑 `python3 tests/validate_phase4.py` 即可复现。每个用例都在全新干净的 Git 仓库里起跑，配独立的外部 SQLite 账本。通过用例使用 Shell 构建器和确定性评审脚本（核对验证回执是否存在，并检查 Git diff）。Node 用例按目录要求放在 `repo-typescript` 下，运行的是 JavaScript 代码。

生成脚本会先校验候选内容、目标 SHA 和审计链，再按白名单导出阶段名、结果、耗时和提交 ID。耗时单位为毫秒；`null` 表示该事件没有可测时间间隔。不会导出运行器原文日志或数据库文件。

- [验证环境](environment.zh-CN.md)与[兼容性矩阵](compatibility-matrix.zh-CN.md)
- [Python](repo-python/summary.zh-CN.md)、[Node](repo-typescript/summary.zh-CN.md)、[Go](repo-compiled/summary.zh-CN.md)
- [准入与失败用例](rollback/admission.zh-CN.md)、[部署失败回滚](rollback/deploy-failure.zh-CN.md)、[中断恢复](rollback/interrupted-recovery.zh-CN.md)、[并发分支改动](rollback/concurrent-ref-change.zh-CN.md)

中断夹具会在补偿意图落盘后、执行回滚 CAS 前主动退出运行器；并发用例会在续跑前向主分支独立提交一次改动；缺失后端用例先用本地后端模拟初始 Bubblewrap 可用，续跑时切回宿主机实际不可用的状态。这些记录均未宣称执行过真实容器或命名空间隔离。
