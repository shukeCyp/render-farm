"""Python 3.10+ 单任务客户端，仅用标准库。不会自动重提或覆盖文件。"""

import argparse
import getpass
import http.client
import json
import os
import ssl
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit


def main():
    parser = argparse.ArgumentParser(description="向渲染农场提交一个任务并保存结果")
    parser.add_argument("--url", required=True, help="服务根地址，例如 https://render.example.com")
    parser.add_argument("--key", type=Path, help="成员密钥文件，省略时在终端隐藏输入")
    parser.add_argument("--ca", type=Path, help="内部 HTTPS 根证书")
    parser.add_argument("--allow-lan-http", action="store_true", help="仅供受保护的测试网络使用")
    parser.add_argument(
        "--gpu", choices=["auto", "LOCAL", "L4", "T4", "G4", "A100", "H100", "CPU"], default="auto"
    )
    parser.add_argument("--height", type=int, choices=[0, 720, 1080, 2160], default=0)
    parser.add_argument("--samples", type=int, default=32)
    parser.add_argument("--frame", type=int, default=1)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    base = urlsplit(args.url)
    if (
        not base.hostname
        or base.username
        or base.password
        or base.query
        or base.fragment
        or base.path not in {"", "/"}
    ):
        parser.error("请输入服务根地址")
    if base.scheme == "https":
        connection = http.client.HTTPSConnection(
            base.hostname, base.port, context=ssl.create_default_context(cafile=args.ca), timeout=120
        )
    elif base.scheme == "http" and (base.hostname == "127.0.0.1" or args.allow_lan_http):
        connection = http.client.HTTPConnection(base.hostname, base.port, timeout=120)
    else:
        parser.error("请使用 HTTPS，或使用本机 127.0.0.1 的 HTTP 服务")
    suffix = args.input.suffix.lower()
    if suffix not in {".mp4", ".mov", ".blend"} or not args.input.is_file():
        parser.error("请选择 MP4、MOV 或 .blend")
    video = suffix != ".blend"
    if args.output.suffix.lower() != (".mp4" if video else ".png") or os.path.lexists(args.output):
        parser.error("输出须为新的 .mp4（视频）或 .png（单帧）文件")
    if not args.output.parent.is_dir():
        parser.error("输出目录不存在")
    size = args.input.stat().st_size
    if not 0 < size <= 1024**3:
        parser.error("输入文件不能为空或超过 1 GiB")
    token = args.key.read_text().strip() if args.key else getpass.getpass("请输入成员密钥 ").strip()
    headers = {"Authorization": "Bearer " + token}

    def request(method, path, body=None):
        extra = (
            {} if body is None else {"Content-Type": "application/octet-stream", "Content-Length": str(size)}
        )
        connection.request(method, path, body, headers | extra)
        r = connection.getresponse()
        if not (200 <= r.status < 300):
            raise SystemExit(f"HTTP {r.status}  {r.read(2048).decode('utf-8', 'replace')}")
        return r

    params = {"kind": "ffmpeg" if video else "blender", "name": args.input.name, "gpu": args.gpu}
    params.update({"height": args.height} if video else {"frame": args.frame, "samples": args.samples})
    with args.input.open("rb") as f:
        job = json.load(request("POST", "/v1/jobs?" + urlencode(params), f))
    endpoint = "/v1/jobs/" + job["id"]
    print("已提交", job["id"], flush=True)
    previous = ""
    while job["status"] in {"queued", "running"}:
        if job["status"] != previous:
            print(job["status"], job["assigned_gpu"] or job["gpu"], flush=True)
            previous = job["status"]
        time.sleep(3)
        job = json.load(request("GET", endpoint))
    if job["status"] != "succeeded":
        raise SystemExit(job["error"] or job["status"])
    r = request("GET", endpoint + "/result")
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        part = Path(tmp) / "result"
        with part.open("xb") as dest:
            while chunk := r.read(1024**2):
                dest.write(chunk)
        if part.stat().st_size != job["result_bytes"]:
            raise SystemExit("结果传输不完整，可从控制台重新下载")
        os.link(part, args.output)
    connection.close()
    print("已保存", args.output)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, OSError, http.client.HTTPException) as exc:
        raise SystemExit(f"等待已中断。请从控制台确认任务状态，以免重复提交。{exc}") from None
