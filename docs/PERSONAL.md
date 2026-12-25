# 个人 Colab 命令行模式

本文介绍单次渲染和仅监听本机的 mine 命令。本人多台电脑请使用[桌面管理端](../README.md)及[Agent 接入](AGENT.md)。

用本人已经开好的 L4 或 T4 会话处理自己的可信文件。命令从本机读取一个文件，检查远端环境，上传素材并把结果下载到指定路径。它不会开机、关机、自动换账号、模拟在线或读取团队队列。

[Google Colab 附加服务条款](https://research.google.com/colaboratory/intl/zh-CN/tos_v6.html)限制向第三方提供直接或间接访问权限，付费计划也适用。请将个人命令留在自己的终端。按[官方常见问题](https://research.google.com/colaboratory/intl/zh-CN/faq.html)，计算资源和时长取决于套餐、余额和供应，空闲后可能回收，无法保证全天有指定 GPU。

## 早上开始工作

可以用 `./farmctl morning` 选择个人 Colab 渲染，按提示输入账号、会话、GPU 型号并拖入单个文件。也可以在项目目录执行以下命令。示例中 `main` 是已登录的 [cm](CM.md) 账号别名，`desk` 是该账号已有的 CLI 会话名。替换为自己的值。网页会话若未被该 CLI 识别，需先用 CLI 建立具名会话。

```bash
cm @main sessions
cm @main status -s desk
```

没有会话时可以由本人执行 `cm @main new -s desk --gpu L4`。新建和使用 GPU 可能消耗计算单元。已有会话直接跳过这一步。

只需要 Blender 时加 `--blender-only`，这与桌面管理端相同，会按需补齐图形库并用指定显卡实渲 64×64。需要同时检查视频与 Blender 时，运行下列准备命令。加 `--dry-run` 可先离线查看计划和校验值。

```bash
./farmctl prepare --account main --session desk --gpu L4
```

准备命令只访问指定的现有会话。它先检查显卡型号，再分别试运行 FFmpeg NVENC 和 Blender Cycles CUDA。已有 Blender 通过检查就直接沿用。若缺失或不可用，命令会在远端下载 [Blender 5.2.4 Linux x64 官方压缩包](https://download.blender.org/release/Blender5.2/)（约 385 MB），使用预先固定的[官方 SHA-256](https://download.blender.org/release/Blender5.2/blender-5.2.4.sha256) 校验，解包到独立目录，通过检查后才将其加入当前内核的 `PATH`。不会替换原有系统程序，也不会修改驱动或 FFmpeg。

检查结果按引擎分别显示。一种可用就能提交对应的任务，命令返回 0。两个引擎都不可用或连接失败则返回 1。更换会话、虚拟机被回收或内核重启后，需重新准备。重新准备可能再次下载软件。

只做视频转码且会话已有支持 NVENC 的 FFmpeg，可以直接运行个人命令。每次提交都会先检查指定的 GPU 和对应引擎，检查失败时不会上传素材。使用 T4 时请把命令中的 `L4` 全部换为 `T4`。

## 提交任务

使用项目 Python 环境。把示例文件名替换为本机文件，输出目录要已存在。第一条是离线预演，只检查参数与文件信息，不访问账号，也不验证云端环境。

```bash
./farmctl personal --account main --session desk --gpu L4 \
  --height 1080 --dry-run clip.mov clip-1080.mp4

./farmctl personal --account main --session desk --gpu L4 \
  --height 1080 clip.mov clip-1080.mp4

./farmctl personal --account main --session desk --gpu L4 \
  --engine cycles --frame 12 --samples 64 --width 1920 --height 1080 --denoise scene.blend scene-0012.png
```

| 输入文件 | 输出 | 设置 |
| --- | --- | --- |
| `.mp4`、`.mov` | `.mp4`，H.264 NVENC，已有音轨转 AAC | `--height` 默认为 0，保留原高度并对齐偶数。也可指定 720、1080、2160 作为高度上限，不放大小图 |
| `.blend` | 单帧 `.png`，默认 Cycles CUDA | `--frame` 为 1 至 1048574，默认 1。 `--samples` 为 1 至 4096，默认 32 |

- 可用 --engine cycles / eevee / workbench、--width、--height、--scale、--camera、--transparent，以及仅 Cycles 的 --denoise、--seed。各项限制见[参数表](AGENT.md)。
- 输入须为非空普通文件。输出采用本机同卷硬链接提交，目标路径已存在或中途被占用时会停止，建议使用本机 APFS 目录。请勿在传输过程中修改源文件。
- 在 Blender 里先选 **文件 → 外部数据 → 打包资源** 并保存，确保场景兼容远端版本。命令只上传单个工程文件，禁用自动脚本、合成器、序列编辑器和 Freestyle。依赖这些功能或外部缓存的场景可能失败或与原效果不同。
- 切勿在挂有私密云盘、持有服务密钥的运行时中打开来源不明的场景或视频。禁用自动脚本无法隔离所有文件解析风险。

## 环境与传输

本机按 `colab-manager 0.1.0` 配套的 `google-colab-cli 0.8.1` 适配。命令通过 `cm @别名` 调用[官方 CLI](https://github.com/googlecolab/google-colab-cli#command-index) 的 `exec`、`upload` 和 `download`。要求远端有 Python 3.10 以上版本、`nvidia-smi`，且会话首张可见显卡匹配所选型号。视频预检实际试编码一帧，Blender 预检检查 Cycles 的 CUDA 设备。环境不满足时不会静默改用 CPU。

本机这版原生 CLI 一次会将整个文件编码或加载到内存。参考 [Google 文件接口说明](https://developers.google.com/colab/api/reference/mcp)，这里按 24 MiB 分片，双向核对 SHA-256。CLI 的远端路径 `/content/render-…` 对应虚拟机中的同一路径。每个任务单独建目录，远端预留至少一个输入、两份输出及渲染缓存的空间。本机需要一份输出和一片临时空间。大文件会有多次请求开销。

## 出错和收工

- 找不到会话时先执行 `cm @main status -s desk`。只支持固定别名，不能用 `best`、`auto`、`all` 或 `default`。若自行准备 Blender，使用带 Cycles CUDA 的[官方 Linux 发行包](https://docs.blender.org/manual/en/latest/getting_started/installing/linux.html)，确保 `blender` 位于同一内核的 `PATH` 中。
- 断网、超时或按下 Ctrl+C 后，远端进程可能仍在运行。先检查会话，确认进程是否结束，再决定是否重试。程序不会自动重跑或断点续传。渲染失败时可在终端打印的远端工作目录中查看 `render.log`。若只在下载阶段失败，优先从该目录找回 `output.mp4` 或 `output.png`。
- 正常完成后程序只清理自己在远端生成的工作文件。异常时可能留有素材或结果，在 Colab 文件面板核对任务目录后清理。确认结果已保存、该会话其他工作也已完成，再用 `cm @main stop -s desk` 释放该实例。释放后其临时文件会丢失。

## 个人网页队列

需要连续投多个文件时，使用 `./farmctl mine --account main --slot L4:desk --open`。同一账号已获准使用的另一会话可追加 `--slot T4:short`。也可以在早上菜单 3 中选择“本机个人队列与网页”。复制终端显示的个人密钥到本机页面。

- 固定监听 127.0.0.1，只允许本人直接使用。不同 cm 别名分别保存队列。保持个人密钥私密，不要对外代理。
- 绑定后，页面显示本机已绑定的会话数量，无法据此推断远端仍然存活。只有真实任务会调用 Colab。每项任务从本机文件一次性执行，云端没有常驻进程。没有空闲保活或自动重新申请。
- 每个会话一次领一项。个人队列的 2 小时等待上限包含传输时间。中断后检查实际远端执行状态。取消本地任务不会保证中止已开始的 Colab 内核任务。未领取的任务留在本机，下一次用同一别名启动时仍会运行。不要在不确定远端状态时重复投递。
- 仅使用自己的可信输入。网页模式的大小和保留期限与[成员指南](API.md)相同。直接拖文件走命令行时，结果保存在输入文件旁。
