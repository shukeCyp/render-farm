# 渲染农场成员指南

向管理员领取**服务根地址**和**本人的成员密钥**。服务仅面向获授权的团队成员。确认你连接了内部网络或 VPN，地址、证书与管理员提供的一致。

## 我想直接在网页上用

1. 打开服务根地址，在“连接渲染农场”粘贴密钥。刷新页面需要重新输入。
2. 选择视频转码或单帧渲染，拖入一个文件。视频支持 MP4、MOV，Blender 请先执行“文件 → 外部数据 → 打包资源”并保存。
3. 默认自动由主控调度分配（`auto`）；本机试跑可选 `CPU`。页面会提示没有匹配节点的情况，此时提交的任务将等待。
4. 点击“提交任务”，在“我的任务”查看状态、取消未完成任务或下载结果。界面每隔约 5 秒刷新。完成后请在 72 小时内下载。

## 我想接入程序

在根地址后加 `/docs` 可在浏览器中使用交互文档。先点 Authorize，只输入密钥，再用 Try it out。机器可读的 OpenAPI 文件在 `/openapi.json`，也可导入随附的 [openapi.json](openapi.json)。这份规范里的请求地址是相对路径，请在客户端设置管理员提供的服务根地址。

所有业务接口需要请求头 `Authorization: Bearer <成员密钥>`。不要把密钥放到地址、项目源码或群消息里。业务接口仅返回本人任务，节点和排队数为全队汇总。

| 方法与路径 | 功能 |
|---|---|
| GET `/v1/pool` | 查看在线节点、设备型号、支持的任务类型、忙闲及全队等待数 |
| POST `/v1/jobs` | 上传一个文件，返回 202 与任务详情，保存其中的 id |
| GET `/v1/jobs?limit=50` | 本人最近的任务，limit 可取 1–200 |
| GET `/v1/jobs/{id}` | 查看单个任务，建议每 3–5 秒查询一次 |
| DELETE `/v1/jobs/{id}` | 取消等待或执行中的任务，已完成的任务不能取消 |
| GET `/v1/jobs/{id}/result` | 成功后下载二进制文件，核对字节数 result_bytes |

### 上传参数

POST 直接发送原始文件作为请求体，须带 `Content-Type: application/octet-stream` 和准确的 `Content-Length`。参数放在 URL 查询串，文件名按 UTF-8 编码。单个输入不超过 32 GiB，结果不超过 32 GiB，每人最多同时排队或运行 5 个任务。请只提交有权处理且可信的素材。

| 参数 | 取值 |
|---|---|
| kind | 视频用 ffmpeg，单帧默认 blender |
| name | 必填。最多 140 字符，含扩展名的原始文件名，不含目录 |
| gpu | 默认 auto（由主控分配至在线 NVIDIA 节点），团队/试跑模式可选 LOCAL 或 CPU |
| height | 视频使用 0 表示原高度，或设为 720、1080、2160 作为高度上限，不放大，按偶数对齐 |
| frame | 仅 Blender。1–1048574，默认 1 |
| samples | 仅 Blender。1–4096，默认 32。Workbench 只接受 1、5、8、11、16、32 |
| engine | 默认 cycles，或 eevee、workbench。后两者需要 NVIDIA 后台图形环境 |
| width、height | Blender 同时指定两项，各 16–8192，设置后默认 100%。省略时沿用场景 |
| scale | Blender 缩放百分比 1–200，最终总像素不超过 8192² |
| transparent、camera | 透明背景 true / false、相机对象名（最长 128 字符） |
| denoise、seed | 仅 Cycles。降噪 true / false、随机种子 0–2147483647 |

输出为 H.264 MP4（原有音轨转 AAC）或 Blender RGBA PNG。视频只保留第一路非封面视频，不保留字幕和章节。单帧渲染会禁用自动脚本、合成器、序列编辑器和 Freestyle。外部缓存、链接库和插件工作流可能不兼容。

### Python 示例

随附的 [client.py](client.py) 使用 Python 3.10+ 标准库，运行后隐藏输入密钥，自动等待并下载到新文件。若单位使用私有 CA，请加 `--ca 公司根证书.pem`。无需安装农场软件。

```bash
python3 client.py --url https://render.example.com --gpu auto --height 1080 input.mov final.mp4
python3 client.py --url https://render.example.com --gpu auto --frame 12 --samples 64 scene.blend frame12.png
```

### curl 示例

替换服务地址和文件名。在本地私密终端设置环境变量 `RENDER_KEY`，脚本中不要硬编码密钥。下列命令通过标准输入给 curl 传入认证头。

```bash
BASE=https://render.example.com
render_request() {
  printf 'Authorization: Bearer %s\n' "$RENDER_KEY" | curl -fsS -H @- "$@"
}
render_request "$BASE/v1/pool"
render_request -H 'Content-Type: application/octet-stream' -X POST --upload-file clip.mov \
  "$BASE/v1/jobs?kind=ffmpeg&gpu=auto&height=1080&name=clip.mov"
render_request -H 'Content-Type: application/octet-stream' -X POST --upload-file scene.blend \
  "$BASE/v1/jobs?kind=blender&gpu=auto&frame=1&samples=32&name=scene.blend"
ID=替换为返回的32位id
render_request "$BASE/v1/jobs/$ID"
# 成功后下载。单帧文件改用 .png 扩展名
render_request "$BASE/v1/jobs/$ID/result" -o finished.mp4
# 若要取消还在等待或执行的任务
render_request -X DELETE "$BASE/v1/jobs/$ID"
```

### 结果与常见错误

任务状态依次为 queued（等待）、running（执行）、succeeded（可下载）。failed 表示失败，请看 error，cancelled 表示已取消。节点失联可能导致运行中的任务重新排队，attempts 表示已领取次数。时间戳为 Unix 秒。

| HTTP 状态 | 怎么处理 |
|---|---|
| 401 / 403 | 检查密钥是否过期、撤销或角色错误 |
| 404 | 核对任务 ID、所属成员和保留期限 |
| 409 | 当前状态不能取消或下载，先查询任务 |
| 411 / 413 / 415 / 422 | 检查文件长度、类型、扩展名、参数或文件名编码 |
| 429 | 等现有任务或并发上传结束后再试 |
| 507 | 调度机容量不足，请联系管理员 |

上传成功但未拿到响应时，请先查任务列表。每次 POST 都会新建一个任务。停止客户端等待不会取消服务端任务。超大结果请用 Python 客户端下载，减少浏览器内存占用。
