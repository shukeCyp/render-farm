# Blender 渲染集群 · 内网 API

基础地址 {{BASE}} 。直接使用 HTTP，无需 API Key、登录、配对或安装客户端。请在能连接此内网的电脑上执行，绕过系统代理。**所有任务分配与节点调度完全由主控服务控制，调用方无权指定目标节点或调度参数。**

## 第一次检查连接，不消耗 GPU

```bash
curl --noproxy '*' -fsS '{{BASE}}/v1/pool'
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary 'render-farm-probe-v1' '{{BASE}}/v1/check'
```

第二条应返回 ok=true、bytes=20。第一条的 nodes 表示在线显卡数量与忙闲汇总，queue 为排队数。nodes 为空时，提示用户在主控端确认 Windows 渲染子电脑已运行 `render-node.exe` 上线。

## 提交和下载

仅渲染用户指定的可信素材。输入为打包资源并保存后的单个 `.blend`，兼容 Blender 5.2.4。**本集群仅支持整镜头 / 帧段单进程连渲，不支持逐帧提交单帧任务**：
- 上传一次 `.blend`，由主控服务自动分配给一台空闲的 Windows NVIDIA 节点，在**同一个 Blender 进程内**一次加载场景、一次编译着色器、连续渲完所有帧并无损打包为单个 `.zip`（内含 `0001.png`、`0002.png`…）回传。
- **多个镜头直接并发提交多个整镜头任务**，主控服务会自动调度到多台在线显卡节点并行渲染。
- 若用户明确要试渲，可下载 `{{BASE}}/v1/sample.blend` 作为场景，使用 `frame=1&frame_end=1&samples=2`。

POST `{{BASE}}/v1/jobs` 。参数放在 URL 查询串，正文直接传 `.blend` 原始字节，使用 `Content-Type: application/octet-stream` 和准确的 `Content-Length`。不要传 multipart、base64 或 JSON。**不要传节点名或自定义调度参数（由主控全权分配）。**

```bash
# 默认：整镜头一次渲染（按 .blend 内自带的起止帧连渲，结果下载为 .zip）
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary @shot.blend '{{BASE}}/v1/jobs?name=shot.blend&engine=eevee&samples=24&width=1080&height=1920'

# 或指定帧段连渲（如 1 到 210 帧，结果下载为 .zip）
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary @shot.blend '{{BASE}}/v1/jobs?name=shot.blend&engine=eevee&frame=1&frame_end=210&samples=24'
```

收到 HTTP 202 后记录返回 JSON 中的 `id`，替换下方 `ID`。每隔 3–5 秒查一次，`queued` 等待，`running` 渲染中，`succeeded` 下载，`failed` 查看 `error`，`cancelled` 已取消。成功后下载为 `.zip` 并解压得到 PNG 序列，核对 `result_bytes`。

```bash
curl --noproxy '*' -fsS '{{BASE}}/v1/jobs/ID'
curl --noproxy '*' -fsS '{{BASE}}/v1/jobs/ID/result' -o result.zip
```

GET `{{BASE}}/v1/jobs?limit=50` 列出最近任务。取消任务使用 `DELETE {{BASE}}/v1/jobs/ID` 。结果保留 72 小时（主控存储紧张时自动按 LRU 清理最旧已完成任务），单个输入上限 32 GiB，结果上限 32 GiB。

## Blender 查询参数

- `name` 必填，带 `.blend` 扩展名的文件名，不含目录，最长 140 字符，按 UTF-8 URL 编码。`kind` 固定为 `blender`，可省略。
- `gpu` 省略即可（仅允许 `auto`，所有任务调度与分配完全由主控服务控制；传入其他设备名或节点/调度参数均返回 HTTP 422）。
- `engine` 默认 `cycles`（OptiX/CUDA）。可选 `eevee`、`workbench`。渲染失败时先报告，不自行更换引擎。
- `all_frames` 默认为 `true`：省略 `frame` / `frame_end` 时自动按 `.blend` 场景自带起止帧在单进程内整镜头连渲并打包为 `.zip`（单次上限 5000 帧、结果上限 32 GiB）。
- `frame` 与 `frame_end` 必须同时指定（范围 1–1048574，且 `frame_end ≥ frame`），用于连渲指定帧段并打包为 `.zip`；**禁止只传 `frame` 进行单帧渲染（返回 HTTP 422）**。`frame_step` 可选，步长 1–100（默认 1）。
- `samples` 默认 32，范围 1–4096。Workbench 仅支持 1、5、8、11、16、32。
- `width` 和 `height` 同时指定，各 16–8192 像素。省略时沿用场景。`scale` 为 1–200 的百分比，缩放后总像素不超过 8192²。
- `transparent` 为 `true` 或 `false`，控制透明背景。`camera` 指定相机对象名称，最长 128 字符。
- `denoise` 为 `true` 或 `false`，`seed` 为 0–2147483647，仅 Cycles 支持。
- 禁用自动脚本、合成器、序列编辑器、多视图和 Freestyle。

控制台 `{{BASE}}/` ，Windows 节点下载页 `{{BASE}}/windows` ，交互文档 `{{BASE}}/docs` ，OpenAPI `{{BASE}}/openapi.json` 。
