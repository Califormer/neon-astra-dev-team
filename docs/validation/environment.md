# Validation environment

English | [简体中文](environment.zh-CN.md)

Workflow 5.1.0, schema 5.0. Source base commit `5cb7cafb92bd84ec5ff01c0d50686e8b19291158` plus the Phase 4 changes in this release. The packaged build metadata identifies the release commit.

| Runtime | Observed version |
| --- | --- |
| Python | 3.12.3 |
| SQLite | 3.45.1 |
| Git | 2.43.0 |
| Node.js | 24.22.1 |
| npm | 12.2.3 |
| Go | 1.27.5 linux/amd64 |
| GCC | 13.3.0 |

The successful pipelines ran locally with the same OS identity and host networking. Bubblewrap and Docker probes both returned WARN. No provider account or hosted inference was required.
