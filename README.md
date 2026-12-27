# 局域网 Blender 渲染集群（主控远控 + Windows 独立 EXE）

纯局域网 **Linux / macOS 桌面主控台 + 多台 Windows 原生 NVIDIA 独立客户端（`render-node.exe`）**。彻底移除云端 Colab 模块与 Windows 批处理/命令行脚本：子电脑只需双击安装一次 `render-node.exe` 即可开机自启、自动配置 Blender 5.2.4、自动重连与自动清理本地目录，并完全由主控电脑统一调度与远程操控。

- **Linux 桌面主控端**：运行 `./打开管理端-Linux.sh`（或 `./farmctl manager`），Ubuntu/Debian 需安装 `sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.1 xclip`。
- **macOS 桌面主控端**：双击 [打开管理端.command](打开管理端.command) 或运行 `./farmctl manager`。
- **Windows 渲染子电脑（免命令行 / 免装 Python / 免装 Blender）**：浏览器打开主控页 `http://<主控IP>:8765/windows` 下载 `render-node.exe` 双击一次即可全自动上线，见 [Windows 节点说明](windows/README-Windows节点.md)。

[Windows 节点说明](windows/README-Windows节点.md) · [Agent 内网接入与参数](docs/AGENT.md) · [个人 OpenAPI](docs/Blender-API.json) · [团队接口](docs/API.md)

## 核心特性

1. **子电脑零配置上机（单一 `render-node.exe`）**
   - 自动复制到 `%USERPROFILE%\render-node\render-node.exe` 并注册 Windows 开机自动启动（`HKCU\...\Run`）。
   - 自动扫描本机已安装的 Blender 4.2+；未安装时自动下载、SHA-256 校验并解压官方便携版 **Blender 5.2.4**。
   - 自动向主控机注册唯一持久化节点凭证，无需人工复制密钥或接触黑框命令行。
   - 内置防休眠（`SetThreadExecutionState`）、禁用控制台 QuickEdit 卡死、断网自动退避重连、崩溃自动重启守护。
   - 启动时、空闲每 30 分钟及异常重启时自动清理本地 `.work` 临时目录与过期日志。
2. **主控台全权远程操控所有子电脑**
   - 实时查看每台子电脑的 IP、显卡型号、Blender 版本、本地磁盘剩余 GB、在线时长与当前渲染任务。
   - 支持单台或全集群一键远程下发：**暂停接单 / 恢复接单 / 清理本地目录 / 重启节点 / 远程更新 EXE / 停止节点**。
   - 主控台右上角点击 **「拉取最新 EXE」** 将 GitHub Releases 的 `render-node.exe` 缓存到主控机，局域网子电脑即可免外网极速下载与一键远程热更新。
3. **主控独占调度 + 整镜头连渲**
   - **所有任务分配完全由主控服务控制，调用方无权指定节点或调度参数**（提交时无需也不能指定单台机器/显卡）。
   - 内网默认整镜头单进程连渲，一次上传 `.blend`、一次加载场景并连续渲染全部帧打包 `.zip` 返回，避免单帧来回传输浪费时间。
   - 主控队列存储默认上限 64 GiB，空间紧张时自动按 LRU 淘汰最旧的失败/已完成任务，防止 HTTP 507。

## 快速开始

1. 在主控电脑运行 `./打开管理端-Linux.sh`（或 `./farmctl manager`），启动内网服务（默认监听本机私网 IP 与 `8765` 端口）。
2. 在主控台右上角点击 **「拉取最新 EXE」**（将最新版 `render-node.exe` 缓存到本机）。
3. 在每台局域网 Windows 显卡电脑浏览器打开 `http://<主控IP>:8765/windows`，下载 `render-node.exe` 并双击运行一次即可自动上线。
4. 后续在主控电脑的桌面窗口即可统一查看、暂停、清理、重启或远程更新所有子电脑，无需再到每台电脑前逐个操作。

## 发给 Agent

> 下面是我的渲染农场的接口：http://192.168.10.132:8765/v1/jobs ，文档：http://192.168.10.132:8765/agent.md ，后面渲染 Blender 内容请使用该接口去做。

可在主控台点 **「复制给 Agent」** 获取当前内网 IP 对应的一句话。健康与连通性自检（不提交渲染任务）：

```bash
curl --noproxy '*' -fsS http://192.168.10.132:8765/v1/pool
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary 'render-farm-probe-v1' http://192.168.10.132:8765/v1/check
```

## 本机验证与开发

- 本机 CPU 试跑：`./farmctl demo --port 8766 --open`，上传 [样片.blend](试跑素材/样片.blend)。
- 全量自动化测试与代码检查：
  ```bash
  uv run ruff check farm tests docs windows/run_worker.py
  uv run pytest tests -q
  ```
