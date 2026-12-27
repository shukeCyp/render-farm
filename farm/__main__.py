"""Local administration and foreground supervision for the LAN render farm."""

import argparse
import contextlib
import fcntl
import ipaddress
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from .store import Queue

ROOT = Path(__file__).resolve().parents[1]
STATE = Path(os.getenv("FARM_HOME", ROOT / ".state")).resolve()
PY = sys.executable
TEAM = STATE / "team"


def cmd(module, *args):
    return [PY, "-P", "-m", module, *map(str, args)]


def local_key(q, name, role):
    path = q.path / (name + ".key")
    if not path.exists():
        q.key(name, role, rotate=True, out=path)
    return path


def allowed_host(host):
    addr = ipaddress.IPv4Address(host)
    return addr.is_loopback or any(
        addr in ipaddress.ip_network(cidr)
        for cidr in ["192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "100.64.0.0/10"]
    )


def stop_process(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def supervise(services, env, url, open_browser, should_stop=None, *, children=None):
    if children is None:
        children = {}
    failures = {}
    awake = None

    def exit_now(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, exit_now)
    signal.signal(signal.SIGHUP, exit_now)
    try:
        if sys.platform == "darwin" and shutil.which("caffeinate"):
            awake = subprocess.Popen(
                ["caffeinate", "-i", "-s", "-w", str(os.getpid())], start_new_session=True
            )
        elif (
            sys.platform.startswith("linux")
            and Path("/run/systemd/system").is_dir()
            and shutil.which("systemd-inhibit")
        ):
            with contextlib.suppress(OSError):
                awake = subprocess.Popen(
                    [
                        "systemd-inhibit",
                        "--what=idle:sleep",
                        "--who=render-farm",
                        "--why=Blender rendering",
                        "sleep",
                        "infinity",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        print(f"控制台  {url}/\n接口文档  {url}/docs\n保持此窗口打开，按 Ctrl+C 停止。", flush=True)
        while should_stop is None or not should_stop():
            for key, args in services.items():
                if key in children:
                    if children[key].poll() is None:
                        continue
                    now = time.monotonic()
                    failures[key] = [t for t in failures.get(key, []) if t > now - 60] + [now]
                    if len(failures[key]) > 4 and should_stop is not None:
                        time.sleep(8)
                    elif len(failures[key]) > 4:
                        raise SystemExit(f"{key} 连续退出，请查看上方错误。")
                    print(f"{key} 已退出，2 秒后重启。", flush=True)
                    time.sleep(2)
                children[key] = subprocess.Popen(args, env=env, cwd=ROOT, start_new_session=True)
            if open_browser:
                try:
                    with socket.create_connection((env["API_HOST"], int(env["API_PORT"])), timeout=0.4):
                        webbrowser.open(url)
                    open_browser = False
                except OSError:
                    pass
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n正在停止本地服务。")
    finally:
        for p in reversed(list(children.values())):
            stop_process(p)
        if awake:
            stop_process(awake)


def start(args):
    demo = args.action == "demo"
    host = "127.0.0.1" if demo else args.host
    if not allowed_host(host):
        raise ValueError("仅可绑定本机、私网或内部 VPN 地址。请勿绑定公网地址或所有网卡。")
    if not 1024 <= args.port <= 65535:
        raise ValueError("端口范围 1024–65535")
    extra = []
    if not demo:
        if args.cert and args.tls_key:
            if not args.cert.is_file() or not args.tls_key.is_file():
                raise ValueError("证书或私钥文件不存在")
            extra = ["--ssl-certfile", str(args.cert.resolve()), "--ssl-keyfile", str(args.tls_key.resolve())]
        elif args.cert or args.tls_key:
            raise ValueError("请同时提供 --cert 与 --tls-key")
        elif not ipaddress.ip_address(host).is_loopback:
            if not args.allow_lan_http:
                raise ValueError("请提供 TLS 证书，或仅在可信加密内网显式加 --allow-lan-http。")
            print("注意，当前 HTTP 不加密。仅可在可信的加密网络内测试。")
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        check.bind((host, args.port))
    mode = "demo" if demo else "team"
    q = Queue(STATE / mode)
    env = dict(
        os.environ,
        FARM_HOME=str(STATE),
        FARM_STATE=str(q.path),
        FARM_MODE=mode,
        API_HOST=host,
        API_PORT=str(args.port),
    )
    url = f"{'https' if extra else 'http'}://{host}:{args.port}"
    services = {
        "API": cmd(
            "uvicorn",
            "farm.api:create_app",
            "--factory",
            "--host",
            host,
            "--port",
            args.port,
            "--no-access-log",
            "--no-proxy-headers",
            "--timeout-graceful-shutdown",
            "8",
            *extra,
        )
    }
    with (q.path / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_NB | fcntl.LOCK_EX)
        except BlockingIOError as exc:
            raise ValueError("该队列已经启动，请先关闭原窗口。") from exc
        if demo:
            key = local_key(q, "local", "member")
            node = local_key(q, "cpu", "worker")
            print("本机试跑 · 只处理你自己的可信文件，不要对外转发。")
            if sys.stdout.isatty():
                print("复制以下试跑密钥进入控制台\n" + key.read_text().strip())
            else:
                print(f"试跑成员密钥文件  {key}")
            services["CPU"] = cmd("farm.worker", "--demo", "--url", url, "--gpu", "CPU", "--key-file", node)
        else:
            print("团队队列 · 仅接收获授权的独立渲染节点。")
        supervise(services, env, url, args.open)


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args and args[0] in {"worker", "manager"}:
        os.execv(PY, cmd("farm." + args[0], *args[1:]))
    parser = argparse.ArgumentParser(prog="./farmctl", description="局域网 Blender 渲染农场 · 主控管理")
    sub = parser.add_subparsers(dest="action", required=True)
    for name, helptext in [
        ("demo", "本机 CPU 试跑"),
        ("serve", "团队接口与队列"),
    ]:
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--port", type=int, default=8765)
        p.add_argument("--open", action="store_true", help="启动后打开浏览器")
        if name == "serve":
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--cert", type=Path)
            p.add_argument("--tls-key", type=Path)
            p.add_argument("--allow-lan-http", action="store_true")
    issue = sub.add_parser("key", help="签发团队密钥")
    issue.add_argument("name")
    issue.add_argument("--worker", action="store_true")
    issue.add_argument("--rotate", action="store_true")
    issue.add_argument("--out", type=Path, help="密钥写入新文件，禁止覆盖")
    sub.add_parser("revoke", help="撤销密钥并取消该成员的活跃任务").add_argument("name")
    for name, desc in [
        ("manager", "打开局域网集群主控桌面端"),
        ("worker", "启动渲染节点"),
    ]:
        sub.add_parser(name, help=desc)
    a = parser.parse_args()
    if a.action in {"demo", "serve"}:
        return start(a)
    q = Queue(TEAM)
    if a.action == "key":
        if a.out and (os.path.lexists(a.out) or not a.out.parent.is_dir()):
            raise ValueError("密钥需写入现有目录下的新文件")
        token = q.key(a.name, "worker" if a.worker else "member", a.rotate, out=a.out)
        if not a.out:
            print(token)
    elif a.action == "revoke":
        q.revoke(a.name)
        print("已撤销该密钥。")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
    except (KeyboardInterrupt, EOFError):
        pass
