# 贡献指南

[English](CONTRIBUTING.md) | 简体中文

从干净的工作区切出新分支开始开发。环境需要 POSIX、Git、Python 3.11 及以上、SQLite 3.35 及以上。核心运行时只用 Python 标准库。请以普通用户在仓库根目录执行：

```sh
python3 -B -m unittest discover -s tests
python3 -B scripts/verify_workflow_gate.py --self-test
```

第二条命令会顺带检查同级目录的 `tool-library`；如果工具库放在别处，用 `--tool-library-dir PATH` 指定。两个项目一起改时，请把工具库的测试也跑一遍。Linux CI 会测原生可执行文件指纹固定（pinning）；特权沙箱冒烟测试需要带 Bubblewrap 的一次性 Linux runner。

凡是改了行为，都要补回归测试。新增函数控制在 100 行以内；已有函数缩减后顺手收紧复杂度基线。行为有变化时，同步更新 CLI 参考文档和更新日志。提 PR 时写清改了什么、怎么复现，以及有没有跳过的检查项。

本地配置、个人信息、生成产物和凭据不要提交进仓库。涉及安全漏洞请按 [SECURITY.zh-CN.md](SECURITY.zh-CN.md) 反馈。
