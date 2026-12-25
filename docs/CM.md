# 在管理员电脑上使用 cm

项目调用已安装的 `colab-manager`，沿用原有登录和会话。这里按本机 `colab-manager 0.1.0` 及其环境中的 `google-colab-cli 0.8.1` 编写。进入项目目录后，用 `./farmctl cm` 代替 `cm` 即可。命令先从 PATH 查找 `cm`，再尝试 `~/.local/bin/cm`。换机器后需要单独安装原工具。

[个人桌面管理端](../README.md)读取本机账号别名，支持查询用量、勾选开机和接入或释放具名会话。接入后每 3 分钟检查这些账号的资源清单。其余 cm 命令可以从本机终端执行。远程渲染 API 无权调用 cm 管理功能。Colab 会话不会因出现在报表中就接入共享队列。请勿将 cm 的配置目录、凭据、会话文件或原始命令输出放在共享区。

## 早上查看算力

```bash
uv run python -m farm.cm report
```

新增的 `report` 手动执行一次 `cm usage --json`，最长等待 90 秒。cm 会联网查询，并可能刷新本地 OAuth 凭据。项目只打印下列汇总，不保存查询结果。管理员也可在本地 Python 中调用 `from farm.cm import summary` 后执行 `summary()`，成功返回字典，查询或解析失败时抛出 `CMError`。

| 字段 | 如何理解 |
| --- | --- |
| `accounts_total` / `accounts_ok` | 账号总数与查询成功数。其余统计只包含查询成功的账号。 |
| `total_balance` / `total_rate_hourly` | 算力余额合计（CU）与当前每小时消耗合计（CU/h）。各账号独立，余额不能合并使用。 |
| `eligible_gpu_accounts` | 各型号对应的有申请资格的账号数。一个账号可计入多个型号。实际能否分配取决于当时的资源。 |
| `total_active_assignments` / `active_by_accelerator` | 活跃实例总数与按设备分组的数量，包括 CPU 等。明细缺失记为 `UNKNOWN`，未识别型号记为 `OTHER`。 |

若成功数低于总数，在终端运行 `cm auth check` 定位账号。若均为零，先用 `cm ls` 确认是否已登录。汇总不带邮箱、账号别名、备注、会话名、节点 ID 或原始错误。余额和设备数量仍属于内部信息。

## 原工具命令速查

以下沿用 `cm` 简写。把 `work` 换成实际别名。除新增的 `report` 外，参数、交互确认、输出和退出码均由原工具处理，**原生命令的输出不会脱敏**。

| 目的 | 命令与说明 |
| --- | --- |
| 检查安装 | `cm version`、`cm --help`、`cm auth --help` |
| 登录或导入 | `cm add work --open` 进行 OAuth 登录。已有原生登录时可用 `cm import work --no-copy-sessions`，省略该选项则默认复制本地会话。 |
| 管理账号 | `cm ls`、`cm auth check work`、`cm auth login work --open`、`cm auth note work '个人测试'`、`cm auth rename work studio`。删除账号及本地凭据前看 `cm auth rm --help`。 |
| 选择账号 | `cm use work` 改变默认账号，额外加 `--sync-keyring` 会改写系统钥匙串。项目不会主动切换账号。 |
| 查看算力 | `cm usage --gpu L4`、`cm usage --gpu T4 --only-active`、`cm usage --sort rate`、`cm usage --watch 60`。最后一条仅刷新监控画面，用 Ctrl+C 退出。 |
| 查询符合条件的账号 | `cm pick --gpu L4 --idle --min-balance 5` 返回符合条件且余额最高的账号别名，不会分配实例。 |
| 查看会话 | `cm sessions` 包含网页端实例。用 `cm sessions work` 限定账号。 |
| 调用原生 CLI | `cm @work sessions` 与 `cm run work sessions` 等价。原工具支持 `@default` 和显式 `@best`。查看 `cm env work` 可获得当前终端使用的环境设置，其中包含本机路径。 |
| 释放实例 | 先用 `cm sessions work` 核对名称并保存结果。`cm stop work 会话名` 会直接释放指定实例。批量操作见 `cm stop --help`，可能同时影响网页端。完成后再查一次会话，避免只凭退出码判断。 |

监控不会延长 Colab 会话。请勿用多账号轮换绕过配额。使用原生命令时遵守 [Colab 使用限制](https://research.google.com/colaboratory/faq.html)。
