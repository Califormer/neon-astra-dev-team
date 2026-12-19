# 验证环境

[English](environment.md) | 简体中文

工作流版本 5.1.0，Schema 5.0。源码基于提交 `5cb7cafb92bd84ec5ff01c0d50686e8b19291158` 叠加本版 Phase 4 改动；发布提交见打包元数据。

| 运行时 | 实测版本 |
| --- | --- |
| Python | 3.12.3 |
| SQLite | 3.45.1 |
| Git | 2.43.0 |
| Node.js | 24.22.1 |
| npm | 12.2.3 |
| Go | 1.27.5 linux/amd64 |
| GCC | 13.3.0 |

通过的流水线均在本地以同一系统身份和宿主机网络运行。Bubblewrap 与 Docker 探测均返回 `WARN`。全程不依赖任何提供商账号或在线模型推理。
