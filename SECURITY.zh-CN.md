# 安全策略

[English](SECURITY.md) | 简体中文

发现当前 5.x 版本的漏洞，请私下报给仓库维护者。托管平台支持私密漏洞上报时优先走该入口；找不到私密渠道时，可以先开一个公开 issue 请求私密联系通道，不要在 issue 里贴漏洞细节。

反馈时请写明受影响版本或提交、系统平台、Python 和 SQLite 版本、最小脱敏复现步骤、预期行为和实际影响。提交前去掉凭据、私有源码、账本和暴露身份的路径，并留出协调修复的时间再公开细节。

## 操作者核对清单

- 以非 root 普通用户在一次性工作区里跑可信命令。Worktree 共享 Git 对象、引用和当前用户权限，执行前先看一遍脚本和 formula。
- 敏感任务请用独立系统身份和受限文件权限。密钥、anchor 和账本放到阶段脚本碰不到的目录，并保留一份独立可信备份。
- 依赖事件历史前先核对审计状态；校验失败时先查原因再考虑修复。校验覆盖事件链和传入的 anchor，但不能证明阶段输出本身为真，也防不住已经拿到全部签名材料的攻击者。
- 处理私有输入时，除非目标地址和数据范围都经过批准，否则保持远程评估关闭。脱敏会遮蔽独立 64 位十六进制串，以及引号或赋值片段里不少于 16 位的数字串——它可能误伤校验和或数字 ID，也可能漏掉正文里没加引号的数字、被拆开的值或陌生格式的凭据。详见[外发数据边界](README.zh-CN.md#独立安全控制)。
- 在依赖只读评审约束前，请先确认 REVIEW 隔离等级。传入 `--require-review-isolation` 后，仅允许 Bubblewrap 或 Docker 以只读快照执行 REVIEW，不可用时直接失败退出。在缺少 Bubblewrap/Docker 的 Linux 宿主机（如开启 `kernel.apparmor_restrict_unprivileged_userns=1` 的 Ubuntu 24.04）上，本机与模型推理 REVIEW 会在支持时启用 Landlock ABI >= 3 部分防写加固（`landlock_partial`），并在运行后核对工作树与 Git 元数据快照（`st_mode`、`st_size`、`st_ino`、`st_mtime_ns`、`st_ctime_ns`、`.git/HEAD` 及 refs）。Landlock **仅限制文件系统写入**，不限制文件读取和网络访问，也无法阻止同 UID 进程执行 `chmod` 或 `utime`，这类改动会由事后快照检查拦截并记为 `REVIEW_MUTATED_CANDIDATE`。审计日志独立记录 `runner_isolation`、`codex_sandbox_bypass`（按 argv 参数解析，覆盖 `--yolo`、`-s`/`--sandbox` 及 `-c`/`--config sandbox_mode=` 等写法）以及结构化裁决存档文件（`review-verdict-<run_id>.json`）。
- 新运行默认强制结构化 JSON 评审结论（旧版纯文本 Shell 评审器需显式传 `--no-require-structured-verdict` 或已弃用的 `--allow-legacy-verdict`，legacy 路径计划在 `v6.0.0` 移除）。
- 下载发布包后，拿可信的独立发布记录核对摘要；光靠压缩包里自带的校验文件不能证明发布包可信。
