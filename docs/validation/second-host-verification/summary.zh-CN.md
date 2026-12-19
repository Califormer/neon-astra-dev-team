# 独立第二宿主机洁净环境（PyPI + Bubblewrap）验证记录

[English](summary.md) | 简体中文

本记录在另一台独立 Linux 服务器（`Ubuntu 24.04.2 LTS`，内核 `6.8.0-90-generic` `x86_64`，XFS 文件系统）上完成：宿主机无本地源码检出，直接新建空白 Python 虚拟环境并从公网 PyPI 安装运行。

- **范围说明**：由同一维护者在独立宿主机上执行（不同系统镜像、内核、文件系统，且具备可用的非特权 Bubblewrap 命名空间）。本记录用于验证脱离开发机后的公网 PyPI 打包完整性、Bubblewrap 沙箱隔离以及端到端晋升/拦截路径，不虚构外部第三方组织身份。

## 宿主机探测（`neon-astra --doctor --json`）

| 检查项 | 结果 | 实测详情 |
| --- | --- | --- |
| 系统 / 内核 / 文件系统 | PASS | Ubuntu 24.04.2 LTS，Linux `6.8.0-90-generic`，`xfs` |
| Python / SQLite / Git | PASS | Python `3.12.3`，SQLite `3.45.1`（WAL），Git `2.43.0` |
| Bubblewrap（`/usr/bin/bwrap`） | **PASS** | `namespace execution succeeded`（`sandbox_posture.resolved = "bubblewrap"`） |
| Docker | WARN | 该宿主机未安装 Docker |

## Bubblewrap 强制隔离端到端实测（`--require-sandbox --require-review-isolation`）

在公网 PyPI 安装后的全新独立 Git 仓库（`calc.py` + `test_calc.py`）上连续执行两组用例：

| 用例 | Run ID | 策略与沙箱 | 评审结论 | `main` 分支变化 | 留存裁决文件 |
| --- | --- | --- | --- | --- | --- |
| 干净改动（`add_mul`） | `718b0ce1` | `bubblewrap`、`require_structured_verdict=true`、`require_review_isolation=true` | `PASS`（`DONE`，退出码 `0`） | 推进 `f1e3d868` -> `abbc200b` | `.neon-astra/review-verdict-718b0ce1.json` |
| 缺陷改动（`add_div`） | `b7455ade` | `bubblewrap`、`require_structured_verdict=true`、`require_review_isolation=true` | `BLOCKED`（`FAILED`，退出码 `1`，`ZERO_DIVISION`） | 保持 `abbc200b` 不动 | `.neon-astra/review-verdict-b7455ade.json` |

## 洁净安装捕获并在 `5.1.1` 正式版修复的打包缺陷

- 在该宿主机实装 `5.1.1-rc.2` wheel 后运行 `neon-astra-gate --self-test`，触发了 `zero_import` 与 `complexity` 两项失败：原因是 `scripts/na_core/complexity.py` 硬编码了 `core / "scripts/..."`，而 PyPI wheel 将脚本打包在 `neon_astra/_scripts/` 下。
- `5.1.1` 已修复 `complexity.py`，同时兼容源码目录 `scripts/` 与 wheel 目录 `_scripts/` 并将基线键名统一归一化为 `scripts/...`，同时在 `tests/test_package_release.py` 补齐了回归单测，并在公网发布 `5.1.1` 后于该宿主机重新通过 `pip install neon-astra-dev-team==5.1.1` 与 `neon-astra-gate --self-test` 全量校验。
