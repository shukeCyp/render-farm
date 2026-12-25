# Windows 渲染节点接入指南（原生 Blender + NVIDIA，免 Docker）

每台 Windows 电脑直接运行原生 Blender（优先使用 Cycles OptiX，不支持 OptiX 的显卡自动回落到 CUDA，绝不回落到 CPU），自动连入 Linux / macOS 主控机，与 Colab（例如 2 台 T4）共用同一渲染队列。

## 1. Windows 电脑前置准备

1. 安装 [Blender 4.2+](https://www.blender.org/download/)（因使用 `--offline-mode` 参数，需 4.2 及以上版本；建议与 Colab 保持一致的 Blender 5.2.x，默认安装到 `C:\Program Files\Blender Foundation\...` 即可自动识别）。
2. 确保 NVIDIA 显卡驱动正常（命令行运行 `nvidia-smi` 能看到显卡型号）。

## 2. 获取节点程序（二选一）

- **方式一：独立可执行包（推荐，免装 Python / Docker）**
  从 GitHub Releases 下载 `render-farm-windows-node-exe-*.zip`，解压到任意目录（例如 `D:\render-node\`），目录内包含 `render-node.exe` 和 `启动渲染节点.bat`。
- **方式二：轻量源码包（适合已安装 Python 3.10+ 或 uv 的机器）**
  下载 `render-farm-windows-node-src-*.zip` 解压，或将本项目的 `farm\` 与 `windows\` 文件夹复制到每台 Windows 电脑（只依赖 Python 标准库和 `httpx`，无需安装 FastAPI/pywebview）。

> 不要拷贝主控机的 `.state`、`cm` 凭据或 `.venv`。

## 3. 在桌面管理端生成密钥并启动

1. 在主控桌面端点击「内网与 Agent → 启动内网接口」（或直接开机，会自动启动）。
2. 点击右上角 **「＋ 添加 → Windows 节点」**，输入节点代号（如 `win-pc1`），点击 **「生成接入密钥」**。
3. 在 Windows 电脑上任选一种方式启动：
   - **方式 A（推荐）**：在解压目录（或源码包的 `windows\` 目录）打开终端，粘贴管理端生成的一键命令回车：
     ```bat
     启动渲染节点.bat --url http://192.168.1.20:8765 --key rf_你的节点密钥
     ```
   - **方式 B**：直接双击 `启动渲染节点.bat`（独立包也可直接运行 `render-node.exe`），按提示粘贴主控地址和节点密钥。
4. 配置会自动保存在本机 `.win-node\` 目录，**以后只需双击 `启动渲染节点.bat` 即可自动重连**。

## 多卡或自定义路径

- 同一台 Windows 有多张 NVIDIA 显卡时，在管理端为每张卡各生成一个节点代号，分别运行：
  ```bat
  启动渲染节点.bat --device 0 --url http://192.168.1.20:8765 --key rf_卡0密钥
  启动渲染节点.bat --device 1 --url http://192.168.1.20:8765 --key rf_卡1密钥
  ```
- 如果 Blender 安装在非默认盘符，追加 `--blender "D:\Tools\Blender\blender.exe"`。
- 需要更换主控 IP 或重新输入密钥时，运行 `启动渲染节点.bat --reset`。
