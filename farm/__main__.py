"""Local administration and foreground supervision. No account control is served over HTTP."""

import argparse
import contextlib
import fcntl
import ipaddress
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from .mine import slots, spool
from .render import GPU_TYPES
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
        elif sys.platform.startswith("linux") and Path("/run/systemd/system").is_dir() and shutil.which("systemd-inhibit"):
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
        print("\n正在停止本地服务。不会操作任何云主机或 Colab 会话。")
    finally:
        for p in reversed(list(children.values())):
            stop_process(p)
        if awake:
            stop_process(awake)


def start(args):
    demo = args.action == "demo"
    mine = args.action == "mine"
    host = "127.0.0.1" if demo or mine else args.host
    if not allowed_host(host):
        raise ValueError("仅可绑定本机、私网或内部 VPN 地址。请勿绑定公网地址或所有网卡。")
    if not 1024 <= args.port <= 65535:
        raise ValueError("端口范围 1024–65535")
    extra = []
    if not demo and not mine:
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
    mode = args.action if demo or mine else "team"
    bindings = slots(args.slot) if mine else {}
    q = Queue(spool(STATE, args.account) if mine else STATE / mode)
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
        if mine:
            key = local_key(q, "local", "member")
            print("个人 Colab · 只限本人本机，禁止分享密钥、转发或代理。")
            print("仅绑定已有会话，实际显卡在执行时检查。将处理此账号仍在排队的本人任务。")
            with q.db() as db:
                db.execute("DELETE FROM nodes")
            for name, gpu in bindings.items():
                services["个人 " + name] = cmd("farm.mine", args.account, gpu + ":" + name)
            if sys.stdout.isatty():
                print("复制以下个人密钥进入控制台\n" + key.read_text().strip())
            else:
                print(f"本机个人密钥文件  {key}")
        elif demo:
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


def ask(text, default=""):
    prompt = f"{text} [{default}] " if default else text + " "
    return input(prompt).strip() or default


def run_cli(*args):
    return subprocess.run(cmd("farm", *args), check=False).returncode


def personal_menu():
    alias = ask("本人 cm 账号的固定别名")
    session = ask("会话名", "desk")
    gpu = ask("显卡 L4 / T4 / G4 / A100 / H100", "L4").upper()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}", alias) or alias.lower() in {
        "best",
        "default",
        "auto",
        "all",
    }:
        raise ValueError("请填写固定的个人账号别名")
    if gpu not in GPU_TYPES or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", session):
        raise ValueError("卡型或会话名不正确")
    fixed = ["--account", alias, "--session", session, "--gpu", gpu]
    print("1  使用已有会话    2  新申请一个实例（可能消耗 CU）")
    if ask("选择", "1") == "2":
        if ask(f"申请 {alias} 的 {gpu} 实例 {session}，输入 YES 继续") != "YES":
            return
        if run_cli("cm", "@" + alias, "new", "-s", session, "--gpu", gpu):
            return
    print(f"结束时请先保存结果，再用 ./farmctl cm @{alias} stop -s {session} 释放实例。")
    if ask("检查远端环境，按需安装 Blender 5.2.4？[y/N]").lower() == "y":
        run_cli("prepare", *fixed)
    if ask("1 本机个人队列与网页，2 终端逐个拖文件", "1") == "1":
        more = ask("同一账号的其他已开会话（如 T4:short，可留空）")
        extra = ["--slot", more] if more else []
        return run_cli("mine", "--account", alias, "--slot", gpu + ":" + session, *extra, "--open")
    while True:
        source = ask("拖入本人文件并回车，留空返回主菜单")
        if not source:
            break
        paths = shlex.split(source)
        if len(paths) != 1:
            print("请每次拖入一个文件。")
            continue
        src = Path(paths[0]).expanduser().resolve()
        output = ".png" if src.suffix.lower() == ".blend" else ".mp4"
        target = src.with_name(src.stem + "-render-" + time.strftime("%H%M%S") + output)
        if output == ".png":
            opts = ["--frame", ask("帧号", "1"), "--samples", ask("采样数", "32")]
        else:
            opts = ["--height", ask("高度上限 0/720/1080/2160，0 保留原尺寸", "0")]
        run_cli("personal", *fixed, *opts, src, target)


def morning():
    print("渲染农场   /   本机管理")
    while True:
        print(
            "\n1  本机试跑与接口文档     2  团队内网服务\n3  个人 Colab 渲染        4  cm 算力汇总\n5  签发团队密钥            6  cm 命令帮助\n7  打开多电脑管理端\n0  退出"
        )
        choice = ask("选择", "7")
        try:
            if choice == "7":
                return run_cli("manager")
            if choice == "0":
                return
            if choice == "1":
                return run_cli("demo", "--open")
            elif choice == "2":
                host = ask("监听的内网 IPv4，若走本机反向代理请保留默认值", "127.0.0.1")
                if not allowed_host(host):
                    print("请选择私网地址。")
                    continue
                opts = []
                if not ipaddress.ip_address(host).is_loopback:
                    print("HTTP 会明文传输密钥和素材。HTTPS 证书启动方法见 README.md。")
                    if ask("仅在可信加密内网测试，请输入 LAN 继续") != "LAN":
                        continue
                    opts = ["--allow-lan-http"]
                return run_cli("serve", "--host", host, *opts, "--open")
            elif choice == "3":
                personal_menu()
            elif choice == "4":
                run_cli("cm", "report")
            elif choice == "5":
                role = ask("1 成员密钥，2 节点密钥", "1")
                if role in {"1", "2"}:
                    print("密钥只显示一次，请通过安全渠道单独保存。")
                    run_cli("key", ask("请填唯一英文代号"), *(["--worker"] if role == "2" else []))
            elif choice == "6":
                run_cli("cm", "--help")
        except (ValueError, OSError) as exc:
            print(exc)


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args and args[0] in {"cm", "worker", "prepare", "personal", "manager"}:
        os.execv(PY, cmd("farm." + args[0], *args[1:]))
    parser = argparse.ArgumentParser(prog="./farmctl", description="渲染农场 · 本机管理")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("morning", help="早上启动菜单")
    for name, helptext in [
        ("demo", "本机 CPU 试跑"),
        ("mine", "个人 Colab 队列，仅本人本机"),
        ("serve", "团队接口与队列"),
    ]:
        p = sub.add_parser(name, help=helptext)
        p.add_argument("--port", type=int, default=8765)
        p.add_argument("--open", action="store_true", help="启动后打开浏览器")
        if name == "mine":
            p.add_argument("--account", required=True, help="本人的固定 cm 账号别名")
            p.add_argument(
                "--slot", action="append", required=True, help="已有 GPU:会话名，如 L4:desk，可重复"
            )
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
        ("manager", "打开本人多电脑管理端"),
        ("cm", "调用本机 cm 或 report"),
        ("prepare", "预检个人 Colab 会话"),
        ("personal", "本人使用已有 Colab 渲染"),
        ("worker", "启动团队渲染节点"),
    ]:
        sub.add_parser(name, help=desc)
    a = parser.parse_args()
    if a.action == "morning":
        return morning()
    if a.action in {"demo", "mine", "serve"}:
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
