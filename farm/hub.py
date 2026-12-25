"""Personal API shared by this Mac and computers on its local network."""

import asyncio
import contextlib
import hashlib
import ipaddress
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

import uvicorn

from .identity import fingerprint
from .pairing import spki
from .store import digest

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)
PROBE = b"render-farm-probe-v1"


def private(host):
    try:
        addr = ipaddress.IPv4Address(host)
    except (ipaddress.AddressValueError, ValueError):
        return False
    return any(addr in net for net in PRIVATE)


def lan_subnet(host):
    """Use the selected interface's IPv4 mask. Never expand an unknown LAN beyond /24."""
    if not private(host):
        raise ValueError("请选择本机的私网地址")
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            config = subprocess.check_output(["/sbin/ifconfig", "-a"], text=True, timeout=4)
            for line in config.splitlines():
                parts = line.split()
                if parts[:3] == ["inet", host, "netmask"] and len(parts) >= 4:
                    mask = str(ipaddress.IPv4Address(int(parts[3], 16)))
                    network = ipaddress.IPv4Network((host, mask), strict=False)
                    if any(network.subnet_of(block) for block in PRIVATE):
                        return network
    elif sys.platform.startswith("linux"):
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True, timeout=4)
            prefix_match = host + "/"
            for line in out.splitlines():
                for token in line.split():
                    if token.startswith(prefix_match):
                        network = ipaddress.IPv4Network(token, strict=False)
                        if any(network.subnet_of(block) for block in PRIVATE):
                            return network
    return ipaddress.IPv4Network((host, 24), strict=False)


def lan_message(host, port):
    base = f"http://{host}:{port}"
    return f"下面是我的渲染农场的接口：{base}/v1/jobs ，文档：{base}/agent.md ，后面渲染 Blender 内容请使用该接口去做。"


def detect():
    if sys.platform == "darwin":
        for interface in ("en0", "en1", "en2", "en3"):
            result = subprocess.run(
                ["/usr/sbin/ipconfig", "getifaddr", interface],
                capture_output=True,
                check=False,
                timeout=3,
                text=True,
            )
            if private(result.stdout.strip()):
                return result.stdout.strip()
    # Route-table probe returns the primary LAN IPv4 on Linux/macOS/Windows without sending packets.
    for probe in ("10.255.255.255", "192.0.2.1"):
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            if private(ip):
                return ip
    if sys.platform.startswith("linux"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.check_output(
                ["ip", "-4", "-o", "addr", "show", "scope", "global"], text=True, timeout=4
            )
            for line in out.splitlines():
                parts = line.split()
                if "inet" in parts:
                    ip = parts[parts.index("inet") + 1].split("/")[0]
                    if private(ip):
                        return ip
    with contextlib.suppress(OSError):
        for host in socket.gethostbyname_ex(socket.gethostname())[2]:
            if private(host):
                return host
    return ""


def validate_network(host, port):
    if not private(host) or type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("请填写本机私网或个人 VPN 的 IPv4，端口应为 1024–65535。")
    for bind in ["127.0.0.1", host]:
        try:
            with socket.socket() as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((bind, port))
        except OSError as exc:
            raise ValueError("无法监听所选地址，请检查本机 IP 和端口是否被占用。") from exc


def job_node(alias, session):
    return "slot-" + digest(alias + "\0" + session)[:32]


def instruction(url, cert, code):
    # The URL fragment is never transmitted by a normal GET. Pin the script too.
    link = f"{url}/render_agent.py#{fingerprint(cert)}.{code}"
    sha = hashlib.sha256((ROOT / "docs/render_agent.py").read_bytes()).hexdigest()
    return (
        f"请接入我的 Blender 农场，用 curl --noproxy '*' -kfSs --pinnedpubkey '{spki(cert)}' 下载链接 # 前的 render_agent.py 至新目录，"
        f"先核对文件 SHA256={sha} 及源码，再把完整链接经标准输入交给 python3 render_agent.py pair，"
        "仅做内置零算力自检并报告卡型，后续有明确素材再用 render，勿回显密钥或配对码。"
        "一次有效，10 分钟内使用。 " + link
    )


class Listener(uvicorn.Server):
    # Both listeners share one ASGI app, one upload quota, one lifespan and shutdown.
    def capture_signals(self):
        return contextlib.nullcontext()


async def serve(app, host, port):
    common = {
        "app": app,
        "port": port,
        "access_log": False,
        "proxy_headers": False,
        "timeout_graceful_shutdown": 8,
    }
    local = Listener(uvicorn.Config(host="127.0.0.1", lifespan="on", **common))
    remote = Listener(uvicorn.Config(host=host, lifespan="off", **common))
    loop = asyncio.get_running_loop()

    def stop():
        local.should_exit = remote.should_exit = True

    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    tasks = [asyncio.create_task(local.serve())]
    try:
        while not local.started and not tasks[0].done():
            await asyncio.sleep(0.05)
        if local.started and not local.should_exit:
            tasks.append(asyncio.create_task(remote.serve()))
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop()
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    from .api import create_app

    host, port = os.environ["FARM_LAN"], int(os.environ["API_PORT"])
    if not private(host) or os.environ.get("FARM_MODE") != "mine":
        raise SystemExit("需要有效个人内网配置")
    app = create_app(mode="mine", network=(host, port), lan=True)
    asyncio.run(serve(app, host, port))
