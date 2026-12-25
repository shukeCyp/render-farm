"""个人渲染客户端，Python 3.10+ 标准库。仅显式运行 render 和 sample 命令会提交 GPU 任务。"""

import argparse
import getpass
import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

PROBE = b"render-farm-probe-v1"
GIB = 1024**3
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "127.0.0.1/32")
DEFAULT = Path.home() / ".render-farm" / "agent.json"


def emit(**data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def address(host, port):
    ip = ipaddress.IPv4Address(host)
    require(any(ip in ipaddress.ip_network(net) for net in PRIVATE), "仅支持内网 IPv4 地址")
    require(type(port) is int and 1 <= port <= 65535, "端口无效")
    return str(ip), port


def parse_link(text):
    match = re.fullmatch(
        r"https://([0-9.]+):([0-9]{1,5})/render_agent\.py#([0-9a-f]{64})\.([A-Za-z0-9_-]{1,512})",
        text.strip(),
    )
    require(match, "请从标准输入传入完整配对链接")
    host, port, pin, code = match.groups()
    ip, number = address(host, int(port))
    return ip, number, pin, code


def check_pin(der, pin):
    require(hashlib.sha256(der).hexdigest() == pin, "主机证书指纹不符，请重新获取配对链接")


class Client:
    def __init__(self, config):
        self.host, self.port = address(config["host"], config["port"])
        self.pin = config["fingerprint"]
        self.token = config["token"]
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,512}", self.token), "凭据无效")
        pem = config["certificate"]
        check_pin(ssl.PEM_cert_to_DER_cert(pem), self.pin)
        # Trust only this leaf in this process, with IP SAN and validity checks.
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.hostname_checks_common_name = False
        self.context.load_verify_locations(cadata=pem)
        self.context.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)

    @contextmanager
    def request(self, method, path, body=None, size=0):
        c = http.client.HTTPSConnection(
            self.host, self.port, context=self.context, timeout=120, blocksize=128 * 1024
        )
        try:
            c.connect()
            check_pin(c.sock.getpeercert(binary_form=True), self.pin)
            c.auto_open = False
            headers = {"Authorization": "Bearer " + self.token}
            if body is not None:
                headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(size)})
            c.request(method, path, body, headers)
            with c.getresponse() as response:
                require(200 <= response.status < 300, f"HTTP {response.status}，请检查设备授权、任务或参数")
                yield response
        finally:
            c.close()

    def api(self, method, path, body=None, size=0):
        with self.request(method, path, body, size) as response:
            raw = response.read(2 * 1024**2 + 1)
            require(len(raw) <= 2 * 1024**2, "主机响应过大")
            return json.loads(raw)


def safe_config(path):
    if os.name == "posix":
        parent = path.parent.lstat()
        require(
            stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.getuid() and not parent.st_mode & 0o077,
            "请为 --config 指定当前用户专属目录，目录权限须为 700",
        )
    if os.path.lexists(path):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "配置文件必须为独立普通文件")
        if os.name == "posix":
            require(
                info.st_uid == os.getuid() and not info.st_mode & 0o077,
                "配置文件必须归当前用户所有，权限须为 600",
            )


def pair(path, replace):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe_config(path)
    require(replace or not path.exists(), "已有配置，可直接 test，或使用新的 --config 路径或 pair --replace")
    link = getpass.getpass("请粘贴整条配对链接  ") if sys.stdin.isatty() else sys.stdin.readline(2048)
    host, port, pin, code = parse_link(link)
    # Fetch a public certificate without credentials. Authenticate it using the
    # trusted out-of-band fingerprint, then establish a fresh verified TLS session.
    cert = ssl.get_server_certificate((host, port), timeout=15)
    config = {"host": host, "port": port, "fingerprint": pin, "certificate": cert, "token": code}
    client = Client(config)
    with tempfile.TemporaryDirectory(dir=path.parent) as stage:
        temp = Path(stage) / "agent.json"
        with os.fdopen(
            os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
        ) as f:
            token = client.api("POST", "/v1/pair")["token"]
            require(re.fullmatch(r"rf_[A-Za-z0-9_-]{1,509}", token), "主机返回的设备凭据格式有误")
            config["token"] = token
            json.dump(config, f)
            f.flush()
            os.fsync(f.fileno())
        if replace:
            os.replace(temp, path)
        else:
            os.link(temp, path)
    emit(paired=True)
    return Client(config)


def check(client):
    pool = client.api("GET", "/v1/pool")
    require(pool["mode"] == "mine", "请连接个人渲染主机")
    nodes = pool["nodes"]
    reply = client.api("POST", "/v1/check", PROBE, len(PROBE))
    expected = hashlib.sha256(PROBE).hexdigest()
    require(
        reply["ok"] is True and reply["bytes"] == len(PROBE) and reply["sha256"] == expected,
        "传输自检失败，未提交渲染任务",
    )
    cards = {}
    for gpu in ("LOCAL", "L4", "T4", "G4", "A100", "H100"):
        selected = [n for n in nodes if n["gpu"] == gpu]
        if not selected and gpu not in {"L4", "T4"}:
            continue
        cards[gpu] = {"bound": len(selected), "idle": sum(not n["busy"] for n in selected)}
    emit(
        ok=True, bytes=len(PROBE), sha256=expected, cards=cards, queue=pool["queue"], gpu_job_submitted=False
    )


def endpoint(ident):
    require(re.fullmatch("[0-9a-f]{32}", ident), "无效的任务 ID")
    return "/v1/jobs/" + ident


def destination(dest, kind):
    ext = {"ffmpeg": ".mp4", "blender": ".png"}[kind]
    require(
        dest.parent.is_dir() and not os.path.lexists(dest) and dest.suffix.lower() == ext,
        f"请在已有目录中指定未被占用的 {ext} 文件名",
    )


def download(client, job, dest):
    require(job["status"] == "succeeded", "任务尚未成功，先用 jobs 查看状态")
    destination(dest, job["kind"])
    size = job["result_bytes"]
    require(type(size) is int and 0 < size <= 2 * GIB, "结果大小异常")
    checksum = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        part = Path(tmp) / "output"
        with client.request("GET", endpoint(job["id"]) + "/result") as r, part.open("xb") as f:
            while chunk := r.read(1024**2):
                require(f.tell() + len(chunk) <= size, "结果大小不符")
                f.write(chunk)
                checksum.update(chunk)
            require(f.tell() == size, "下载不完整，请使用 download 重试")
        digest = checksum.hexdigest()
        require(job.get("result_sha256", digest) == digest, "结果校验失败，请使用 download 重试")
        os.link(part, dest)
    emit(id=job["id"], saved=str(dest), bytes=size, sha256=digest)


def sample(client, args):
    """Only an explicit sample command may download and enqueue a test scene."""
    destination(args.dest, "blender")
    pool = client.api("GET", "/v1/pool")
    require(
        any(
            n["gpu"] in {"LOCAL", "T4", "L4", "G4", "A100", "H100"} and args.gpu in {"auto", n["gpu"]}
            for n in pool["nodes"]
        ),
        "尚未接入匹配的 GPU，未提交测试任务。请先在主机接入 Windows 节点或开启 Colab 并完成 Blender 准备。",
    )
    with client.request("GET", "/v1/sample.blend") as response:
        size = response.length
        require(size is not None and 0 < size <= 4 * 1024**2, "测试场景大小异常，未提交渲染任务")
        scene = response.read(size + 1)
        require(
            len(scene) == size
            and scene.startswith((b"BLENDER", bytes.fromhex("28b52ffd"), bytes.fromhex("1f8b"))),
            "测试场景不完整或格式错误，未提交渲染任务",
        )
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "sample.blend"
        source.write_bytes(scene)
        args.source = source
        render(client, args)


def scene_params(args):
    require(1 <= args.frame <= 1048574 and 1 <= args.samples <= 4096, "帧号或采样数无效")
    options = {"frame": args.frame, "samples": args.samples, "engine": args.engine or "cycles"}
    if options["engine"] == "workbench":
        require(args.samples in {1, 5, 8, 11, 16, 32}, "Workbench 仅支持 1、5、8、11、16、32 采样")
    if options["engine"] != "cycles":
        require(args.denoise is None and args.seed is None, "仅 Cycles 支持降噪开关与随机种子")
    if args.width is not None or args.height is not None:
        require(
            args.width is not None
            and args.height is not None
            and 16 <= args.width <= 8192
            and 16 <= args.height <= 8192,
            "自定义分辨率须同时传入 --width 和 --height，各为 16 至 8192",
        )
        options.update(width=args.width, height=args.height)
    if args.scale is not None:
        require(1 <= args.scale <= 200, "缩放范围为 1 至 200")
        if args.width is not None:
            require(args.width * args.height * args.scale**2 <= 8192**2 * 10000, "缩放后的输出像素数超过上限")
        options["scale"] = args.scale
    if args.seed is not None:
        require(0 <= args.seed <= 2147483647, "随机种子范围为 0 至 2147483647")
        options["seed"] = args.seed
    if args.camera is not None:
        require(
            args.camera.strip() and len(args.camera) <= 128 and all(ord(c) >= 32 for c in args.camera),
            "相机名称须为 1 至 128 个非控制字符",
        )
        options["camera"] = args.camera
    for flag in ("denoise", "transparent"):
        value = getattr(args, flag)
        if value is not None:
            options[flag] = str(value).lower()
    return options


def render(client, args):
    source = args.source
    suffix = source.suffix.lower()
    require(
        source.is_file() and not source.is_symlink() and suffix in {".mov", ".mp4", ".blend"},
        "请选择已打包的 .blend 场景，视频兼容 MP4 和 MOV",
    )
    kind = "blender" if suffix == ".blend" else "ffmpeg"
    destination(args.dest, kind)
    params = {"kind": kind, "gpu": args.gpu, "name": source.name}
    if kind == "blender":
        params.update(scene_params(args))
    else:
        reserved = (
            args.engine,
            args.width,
            args.scale,
            args.denoise,
            args.transparent,
            args.seed,
            args.camera,
        )
        require(
            args.frame == 1
            and args.samples == 32
            and all(x is None for x in reserved)
            and args.height in {None, 0, 720, 1080, 2160},
            "视频仅支持高度 0、720、1080、2160",
        )
        params.update(height=args.height or 0)
    with source.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        require(0 < size <= GIB, "输入文件不能为空或超过 1 GiB")
        job = client.api("POST", "/v1/jobs?" + urlencode(params), f, size)
    path = endpoint(job["id"])
    previous = ""
    while True:
        if job["status"] != previous:
            previous = job["status"]
            emit(id=job["id"], status=previous, gpu=job.get("assigned_gpu") or args.gpu)
        if previous not in ("queued", "running"):
            break
        time.sleep(3)
        job = client.api("GET", path)
    if previous != "succeeded":
        emit(id=job["id"], status=previous, error=job.get("error"))
        raise SystemExit("任务未成功，未下载结果")
    download(client, job, args.dest)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="个人 Blender 渲染客户端。pair 和 test 不消耗 GPU 算力，sample 和 render 会提交真实任务。"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT)
    sub = parser.add_subparsers(dest="command", required=True)
    commands = {
        name: sub.add_parser(name, help=detail, description=detail)
        for name, detail in [
            ("pair", "从标准输入读取一次性链接并自检"),
            ("test", "检查连接和上传，不调用 GPU"),
            ("jobs", "查看最近任务"),
            ("sample", "渲染 240×160 的 Blender 测试场景，会使用 GPU 并消耗算力"),
            ("render", "渲染 Blender 单帧并等待下载，可能消耗 CU"),
            ("download", "下载指定任务"),
            ("cancel", "取消指定任务"),
        ]
    }
    for p in commands.values():
        p.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    commands["pair"].add_argument("--replace", action="store_true", help="更新已有设备配置")
    run = commands["render"]
    run.add_argument("source", type=Path, help="已打包的 .blend 场景，兼容 MP4、MOV 转码")
    for p in (run, commands["sample"]):
        p.add_argument("dest", type=Path, help="新的输出文件路径，Blender 使用 .png")
        p.add_argument("--gpu", choices=["auto", "LOCAL", "L4", "T4", "G4", "A100", "H100"], default="auto")
    commands["sample"].set_defaults(
        engine="cycles",
        frame=1,
        samples=2,
        width=None,
        height=None,
        scale=None,
        denoise=None,
        transparent=None,
        seed=None,
        camera=None,
    )
    run.add_argument("--engine", choices=["cycles", "eevee", "workbench"], help="默认 cycles")
    run.add_argument("--width", type=int, help="Blender 输出宽度，16–8192，须同时指定高度")
    run.add_argument("--height", type=int, help="Blender 输出高度，16–8192。视频高度上限可选 0/720/1080/2160")
    run.add_argument("--scale", type=int, help="分辨率缩放百分比，1–200")
    run.add_argument("--frame", type=int, default=1, help="帧号，默认 1")
    run.add_argument("--samples", type=int, default=32, help="默认 32。Workbench 支持 1、5、8、11、16、32")
    run.add_argument("--denoise", action=argparse.BooleanOptionalAction, help="仅 Cycles，启用或禁用降噪")
    run.add_argument("--transparent", action=argparse.BooleanOptionalAction, help="启用或禁用透明背景")
    run.add_argument("--seed", type=int, help="仅 Cycles，随机种子 0–2147483647")
    run.add_argument("--camera", help="场景内相机名称，最长 128 字符")
    for p in (commands["download"], commands["cancel"]):
        p.add_argument("id")
    commands["download"].add_argument("dest", type=Path)
    args = parser.parse_args(argv)
    path = args.config.expanduser()
    if args.command == "pair":
        check(pair(path, args.replace))
        return
    require(path.exists(), "尚未配对，请先运行 pair")
    safe_config(path)
    client = Client(json.loads(path.read_text(encoding="utf-8")))
    if args.command == "test":
        check(client)
    elif args.command == "jobs":
        emit(jobs=client.api("GET", "/v1/jobs"))
    elif args.command == "sample":
        sample(client, args)
    elif args.command == "render":
        render(client, args)
    elif args.command == "download":
        download(client, client.api("GET", endpoint(args.id)), args.dest)
    elif args.command == "cancel":
        emit(job=client.api("DELETE", endpoint(args.id)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("已停止本地等待。如已提交任务，请用 jobs 核对状态。") from None
    except ssl.SSLError:
        raise SystemExit("主机证书验证失败，请核对主机地址、时间和配对链接。") from None
    except (OSError, http.client.HTTPException):
        raise SystemExit("连接或文件读写失败。若已提交任务，请先执行 jobs，避免重复消耗算力。") from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SystemExit("配置或服务器响应无效，请核实主机与配对链接。") from None
