# Windows 渲染节点说明（独立可执行版 `render-node.exe`）

每台局域网 Windows 显卡电脑直接运行独立编译的 `render-node.exe`（基于原生 Blender Cycles OptiX/CUDA，绝不回落 CPU），无需安装 Python、uv、Docker，也无需使用任何 `.bat` / CMD / PowerShell 脚本。

## 一键上线步骤

1. 在 Windows 电脑浏览器打开主控机地址：`http://<主控IP>:8765/windows`。
2. 点击 **「下载 render-node.exe」**（也可从 GitHub Releases 直接下载 `render-node.exe`）。
3. **直接双击运行 `render-node.exe`**（若 Windows Defender 弹出蓝色提示，点「更多信息 → 仍要运行」）。

程序会自动完成全部工作：
- 自动安装自身到 `%USERPROFILE%\render-node\render-node.exe` 并注册 Windows 开机自启；
- 自动检测本机 NVIDIA 显卡驱动与 Blender 4.2+（未安装时自动下载、SHA-256 校验并解压官方便携版 **Blender 5.2.4**）；
- 自动向主控机注册唯一持久化节点密钥并立即上线；
- 自动防止系统休眠与控制台 QuickEdit 卡死，断网自动退避重连，异常退出自动清理残留并守护重启；
- 启动时、空闲每 30 分钟及异常恢复时自动清理本地渲染临时目录与过期日志；
- 持续接收主控机统一下发的远程指令：**暂停接单 / 恢复接单 / 清理本地目录 / 重启节点 / 远程更新 EXE / 停止节点**。

## 可选命令行参数（普通单卡机器无需使用）

- 取消开机自启：`render-node.exe --uninstall-autostart`
- 多卡机器启用第 2 张卡：`render-node.exe --device 1`
- 指定其他主控地址或重新配置：`render-node.exe --url http://192.168.10.132:8765 --reset`
- 指定自定义 Blender 路径：`render-node.exe --blender "D:\Tools\Blender\blender.exe"`
- 跨网段手工指定密钥：`render-node.exe --url http://192.168.10.132:8765 --key rf_你的节点密钥`
