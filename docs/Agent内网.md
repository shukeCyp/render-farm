# Blender 渲染农场 · 内网 API

基础地址 {{BASE}} 。直接使用 HTTP，无需 API Key、登录、配对或安装客户端。请在能连接此内网的电脑上执行，绕过系统代理。开机和释放 GPU 由主人在主机管理端操作。所有设备共用一个队列。

## 第一次检查连接，不消耗 GPU

```bash
curl --noproxy '*' -fsS '{{BASE}}/v1/pool'
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary 'render-farm-probe-v1' '{{BASE}}/v1/check'
```

第二条应返回 ok=true、bytes=20。第一条的 nodes 是已接入的显卡，每项有 gpu、busy 和 kinds。nodes 为空或没有用户指定卡型时，先提示用户在主机点「手动开机」。除非用户要求排队，不要在无匹配显卡时提交。仅需测试接口时到此结束。

## 提交和下载

仅渲染用户指定的可信素材。输入为打包资源并保存后的单个 .blend，兼容 Blender 5.2.4。**本农场仅支持整镜头 / 帧段单进程连渲，不支持逐帧提交单帧任务**：
- 上传一次 `.blend`，由一台节点在**同一个 Blender 进程内**一次加载场景、一次编译着色器、连续渲完所有帧并无损打包为单个 `.zip`（内含 `0001.png`、`0002.png`…）一次回传。
- **多个镜头直接并发提交多个整镜头任务**，多台显卡节点会自动各自认领一个完整镜头并行渲染，无需来回切帧传输。
- 若用户明确要试渲，可下载 {{BASE}}/v1/sample.blend 作为场景，使用 `frame=1&frame_end=1&samples=2`。提交会消耗 GPU 算力。

POST {{BASE}}/v1/jobs 。参数放在 URL 查询串，正文直接传 .blend 的原始字节，使用 Content-Type: application/octet-stream 和准确的 Content-Length。不要传 multipart、base64 或 JSON。示例使用 curl，替换本地路径与参数。

```bash
# 默认：整镜头一次渲染（按 .blend 内自带的起止帧连渲，结果下载为 .zip）
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary @shot.blend '{{BASE}}/v1/jobs?name=shot.blend&gpu=auto&engine=eevee&samples=24&width=1080&height=1920'

# 或指定帧段连渲（如 1 到 210 帧，结果下载为 .zip）
curl --noproxy '*' -fsS -H 'Content-Type: application/octet-stream' --data-binary @shot.blend '{{BASE}}/v1/jobs?name=shot.blend&gpu=auto&engine=eevee&frame=1&frame_end=210&samples=24'
```

收到 HTTP 202 后记录返回 JSON 中的 id，替换下方 ID。每隔 3–5 秒查一次，queued 等待，running 渲染中，succeeded 下载，failed 查看 error，cancelled 停止等待。只在成功后下载为 `.zip` 并解压得到 `0001.png` 序列，核对 result_bytes，向用户报告保存位置、assigned_gpu 和任务 ID。

```bash
curl --noproxy '*' -fsS '{{BASE}}/v1/jobs/ID'
curl --noproxy '*' -fsS '{{BASE}}/v1/jobs/ID/result' -o result.zip
```

GET {{BASE}}/v1/jobs?limit=50 列出最近任务。上传超时先检查列表，重复提交会产生新任务。用户明确要求取消任务时使用 DELETE {{BASE}}/v1/jobs/ID ，这不保证立即停止已经运行的云端任务。结果保留 72 小时。最多同时排队或运行 5 个任务，单个输入上限 1 GiB，结果上限 2 GiB。

## Blender 查询参数

- name 必填，带 .blend 扩展名的文件名，不含目录，最长 140 字符，按 UTF-8 URL 编码。kind 固定为 blender，可省略。
- gpu 默认 auto，匹配已接入的任意 GPU（包括局域网 Windows NVIDIA 显卡与 Colab GPU），支持指定 LOCAL（Windows 显卡）、L4、T4、G4、A100 或 H100。
- engine 默认 cycles（CUDA）。可选 eevee、workbench，需 NVIDIA 后台图形环境。渲染失败时先报告，不自行更换引擎。
- all_frames 默认为 true：省略 frame / frame_end 时自动按 `.blend` 场景自带起止帧在单进程内整镜头连渲并打包为 `.zip`（单次上限 5000 帧、结果上限 2 GiB）。
- frame 与 frame_end 必须同时指定（范围 1–1048574，且 frame_end ≥ frame），用于连渲指定帧段并打包为 `.zip`；**禁止只传 frame 进行单帧渲染（返回 HTTP 422）**。frame_step 可选，步长 1–100（默认 1）。
- samples 默认 32，范围 1–4096。Workbench 仅支持 1、5、8、11、16、32。
- width 和 height 同时指定，各 16–8192 像素。省略时沿用场景。scale 为 1–200 的百分比，指定宽高时默认 100。缩放后总像素不超过 8192²。
- transparent 为 true 或 false，可控制透明背景。camera 指定相机对象名称，最长 128 字符。省略时使用场景设置。
- denoise 为 true 或 false，seed 为 0–2147483647，仅 Cycles 支持这两项。
- 禁用自动脚本、合成器、序列编辑器、多视图和 Freestyle。依赖插件或外部缓存的场景可能不兼容。

控制台 {{BASE}}/ ，交互文档 {{BASE}}/docs ，OpenAPI {{BASE}}/openapi.json 。
