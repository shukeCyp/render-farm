# Blender 渲染集群 · 内网 API

基础地址示例 `http://192.168.10.132:8765`（以主控端实时显示的内网地址为准，在线版位于 `/agent.md`）。直接使用 HTTP，无需 API Key、登录、配对或安装客户端。**所有任务分配完全由主控服务统一调度，调用方无权指定节点或调度参数。**

## 第一次检查连接，不消耗 GPU

```bash
curl --noproxy '*' -fsS 'http://192.168.10.132:8765/v1/pool'
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary 'render-farm-probe-v1' 'http://192.168.10.132:8765/v1/check'
```

## 提交和下载

仅渲染用户指定的可信素材。输入为打包资源并保存后的单个 `.blend`，兼容 Blender 5.2.4。**仅支持整镜头 / 帧段单进程连渲（输出 `.zip` 内含 `0001.png` 序列），已关闭单帧提交。**

```bash
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary @shot.blend 'http://192.168.10.132:8765/v1/jobs?name=shot.blend&engine=eevee&samples=24&width=1080&height=1920'
```

收到 HTTP 202 后记录 `id`，每隔 3–5 秒轮询状态，成功后下载为 `.zip` 解压得 PNG 序列：

```bash
curl --noproxy '*' -fsS 'http://192.168.10.132:8765/v1/jobs/ID'
curl --noproxy '*' -fsS 'http://192.168.10.132:8765/v1/jobs/ID/result' -o result.zip
```

## Blender 查询参数

- `name` 必填，带 `.blend` 扩展名的文件名，不含目录，最长 140 字符。
- `gpu` 无需传递（仅允许 `auto`，调度与分配完全由主控服务控制；禁止传入节点名或调度参数）。
- `engine` 默认 `cycles`（OptiX/CUDA），可选 `eevee`、`workbench`。
- `all_frames` 默认 `true`；`frame` 与 `frame_end` 须同时指定（禁止只传 `frame` 的单帧提交），`frame_step` 范围 1–100。
- `samples` 默认 32（1–4096；Workbench 仅支持 1/5/8/11/16/32）。
- `width`、`height` 同时指定（16–8192）；`scale`（1–200）；`transparent`、`camera`、`denoise`、`seed` 同 OpenAPI 说明。

控制台 `http://192.168.10.132:8765/` ，节点下载页 `http://192.168.10.132:8765/windows` ，交互文档 `http://192.168.10.132:8765/docs` 。
