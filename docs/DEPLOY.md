# 团队内网部署与运维

适用于少量互信同事、一个调度进程和若干独立节点。团队 GPU 应为自有或明确允许共享的算力。个人托管 Colab 不接入本拓扑。

```text
成员浏览器 / Python / curl
       │ HTTPS + 每人一个成员密钥
       ▼
Mac 或 Linux 调度主机  ←────  节点 A · L4 0 号卡
FastAPI + SQLite      ←────  节点 B · T4 0 号卡
本机磁盘保存输入和结果          节点通过 HTTPS 主动领取、续约、回传
```

同一办公室或 VPN 内，只需让成员和节点能访问调度主机。GPU 主机无需接受外部入站请求。云 GPU 要有到内网调度机的可达路径，如企业 VPN 或专线。若希望合盖后照常接单，把调度服务放在常开的 Linux 主机上。

## 1. 准备调度主机与密钥

进入项目目录。安装 uv，运行 `uv sync --locked`。Mac 已配置好本项目环境。服务状态默认放入项目内 `.state/team`，可在启动和所有管理命令前统一指定 `FARM_HOME`，例如 `export FARM_HOME="$HOME/.local/share/render-farm"`。用本机磁盘，不要在网盘或共享同步目录里运行 SQLite。

```bash
mkdir -p "$HOME/.render-keys"
chmod 700 "$HOME/.render-keys"
./farmctl key alice --out "$HOME/.render-keys/alice.key"
./farmctl key bob --out "$HOME/.render-keys/bob.key"
./farmctl key node-l4 --worker --out "$HOME/.render-keys/node-l4.key"
./farmctl key node-t4 --worker --out "$HOME/.render-keys/node-t4.key"
```

每个密钥文件只允许所属用户读取和写入，签发不会覆盖文件。省略 `--out` 时只在终端显示一次。团队库只存密钥摘要。成员只能查看自己的作业，节点密钥可以领取匹配的团队任务并读取素材，务必将它交给受信任的专用机器。用专用安全渠道分发密钥，不要通过群聊、URL 或代码仓库传递。

- 轮换同一成员密钥用 `./farmctl key alice --rotate --out "$HOME/.render-keys/alice-v2.key"`，旧密钥立即失效，同一成员仍可查看之前的结果。轮换节点时同样带 `--worker` 并更新节点文件、重启节点。
- `./farmctl revoke alice` 会撤销密钥并取消该成员排队和执行中的任务。撤销节点密钥后其新请求会失败，未完成的租约将到期。不要把有历史记录的代号用于另一个人。

## 2. 选择稳定内网入口

在路由器或网管处为调度机保留固定私网 IP。Mac 可用 `ipconfig getifaddr en0` 查常用网卡地址。以下示例假设调度机是 192.168.1.20，请替换。防火墙只允许受信成员网段及节点网段访问所选 TCP 端口。

**建议用 HTTPS。** 使用由单位 CA 或受信 CA 签发、包含内网域名或 IP 的证书，私钥仅保存在调度主机。

```bash
./farmctl serve --host 192.168.1.20 --port 8765 \
  --cert /secure/render-chain.pem --tls-key /secure/render.key
```

成员用与证书匹配的域名或 IP 访问，例如 `https://render.example.com:8765/`，接口文档位于同一根地址下的 `/docs`。内部 CA 需先在成员电脑上建立信任。向可信网络分享前，用另一个成员密钥检查任务隔离。接口规范无需登录即可打开，任务、结果和节点概览需要认证。

如果已有公司网关，运行 `./farmctl serve`，仅监听 127.0.0.1，由同机网关在内网提供 HTTPS。将完整根路径转发给团队调度机，保留 Authorization、Content-Length 和 X-Lease，允许 2 GiB 的回传请求和长传输。可把 `/internal/` 限于节点网段。禁用含凭据或文件名的请求日志。业务请求不接受跨域访问，不要把个人或试跑入口转发出去。

在可信、另有加密保护的测试网络内，可显式使用 `./farmctl serve --host 192.168.1.20 --allow-lan-http`。此时应用层没有加密，密钥和内容可被网络观察者读取。不要做公网端口映射。没有内网地址时会拒绝绑定，程序不会自行申请域名、配置路由或穿透内网。

## 3. 配置获授权的渲染节点

为每台节点准备 Linux x86_64、uv、Docker、NVIDIA 驱动和 [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/docker-specialized.html)。若使用云主机，可参考 [Compute Engine GPU 机型](https://docs.cloud.google.com/compute/docs/gpus/) 做选型。建立内网连接后检查 `nvidia-smi`。建议使用专用主机和非 root 用户，避免把含个人资料的机器当共享节点。

将 [节点部署包](../渲染农场-节点部署.zip) 解压到节点，例如 `/opt/render-farm`，确认有执行权限。通过安全渠道把节点自己的密钥单独放到该用户的个人目录。不要复制调度机的 `.state`、成员密钥、cm 或任何 Google 登录文件。

```bash
cd /opt/render-farm
chmod +x farmctl
chmod 600 "$HOME/node.key"
uv sync --locked
docker build -t render-node:1 .
./farmctl worker --url https://render.example.com:8765 \
  --gpu L4 --device 0 --key-file "$HOME/node.key"
```

- 内部证书可追加 `--ca-file /secure/company-root.pem`。HTTP 测试时，地址使用 http 且另加 `--allow-lan-http`。首次构建需能获取 Ubuntu 软件包与 Blender 官方安装包，镜像内检查 Blender 版本和 NVENC 编码器。
- T4 节点改为 `--gpu T4`。同机双卡启动两个进程，各自使用唯一的节点密钥、对应卡型和不同的 `--device` 索引。预检只上报实际可用的引擎。若只看到 Blender，检查 FFmpeg 的 h264_nvenc 和驱动的 video 能力。若只看到 FFmpeg，检查 Blender CUDA 支持。
- 对每项任务单独启动容器，使用[只读根目录、无网络和资源约束](https://docs.docker.com/engine/containers/run/)。每容器 4 CPU、12 GiB 内存、384 个进程、1 GiB 临时目录，单个输出文件上限 2 GiB。只挂载该任务的只读输入和可写输出目录。使用普通 Docker UID 映射，若使用 rootless 或用户命名空间需先验证挂载目录的写入权限。Docker 访问权限敏感，节点与输入须可信。
- Linux 服务示例见 [render-worker.service](../deploy/render-worker.service)。先把其中 URL、用户、路径、设备和证书参数改成实际值，手动运行通过后再交给系统服务管理器。需要常开运行时，按单位的作业管理规则启用。未在此 Mac 上安装任何后台服务。

## 4. 验收、日常维护与故障处理

1. 先用 `/healthz` 检查 API，预期 mode 为 team。进入网页，检查在线节点和设备。只有匹配的节点才能处理对应的任务，auto 不使用 CPU。
2. 用小视频试一次 L4 和 T4，再用包含相机、已打包的简单场景各试一帧。检查任务返回的 assigned_gpu、下载文件、节点日志和显卡利用率。测试 Ctrl+C 停止节点后任务能否在 90 秒租约过期后被其他匹配节点重新领取。
3. 验证成员 B 查不到成员 A 的任务。之后分发成员接口包和地址，密钥单独给本人。
4. 渲染超时默认为 12 小时，传输每次最多 1 小时。传输、格式或渲染错误会标记失败。取消后拒绝回传，节点通常在下一次续约时停止渲染。网络中断期间可能有部分重复计算。节点离线不代表云主机已停机。
5. 任务和文件保留在调度主机，每个模式单独限额 32 GiB，接收输入时预留 2 GiB 给结果，最多同时 8 个上传。成功、失败、取消后的任务和文件约 72 小时后清理。排队中的任务一直保留，请取消不需要的任务。高并发、大文件场景需另行规划磁盘和独立对象存储。使用单个调度进程，不要启用 uvicorn 多进程。
6. 每天收工前确认任务结束、结果另存，关闭脚本窗口并按需停止云资源。备份时先停止服务，整体备份团队状态目录到受保护的位置。只有一台调度机，磁盘损坏时需依赖备份恢复。
