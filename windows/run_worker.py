"""Interactive & CLI launcher for native Windows NVIDIA Blender render workers.

Supports both source execution (Python/uv) and PyInstaller frozen standalone `render-node.exe`.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

FROZEN = bool(getattr(sys, "frozen", False))
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / ".win-node"


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _ensure_httpx() -> None:
    if FROZEN or importlib.util.find_spec("httpx") is not None:
        return
    print("首次运行：正在安装轻量依赖 httpx …", flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "httpx"], check=True)


def _load_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _prompt(label: str, default: str = "") -> str:
    tip = f" [{default}]" if default else ""
    value = input(f"{label}{tip}: ").strip()
    return value or default


def main() -> int:
    _configure_stdio()
    # Internal dispatch when bundled as a single-file PyInstaller executable.
    if len(sys.argv) >= 2 and sys.argv[1] == "--run-render":
        from farm.render import main as render_main

        sys.argv = [sys.argv[0], *sys.argv[2:]]
        render_main()
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--run-worker":
        from farm.worker import main as worker_main

        sys.argv = [sys.argv[0], *sys.argv[2:]]
        worker_main()
        return 0

    parser = argparse.ArgumentParser(description="Windows 原生 NVIDIA Blender 渲染节点启动器")
    parser.add_argument("--url", help="Linux 主控机地址，例如 http://192.168.1.20:8765")
    parser.add_argument("--key", help="在 Linux 管理端生成的节点密钥")
    parser.add_argument("--device", type=int, default=None, help="NVIDIA GPU 索引（默认 0）")
    parser.add_argument("--blender", help="手动指定 blender.exe 路径（留空自动查找）")
    parser.add_argument("--label", help="节点显示名称（留空自动识别主机名与显卡型号）")
    parser.add_argument("--reset", action="store_true", help="重新填写配置")
    args = parser.parse_args()

    _ensure_httpx()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    device = args.device if args.device is not None else 0
    cfg_file = CONFIG_DIR / f"node-gpu{device}.json"
    key_file = CONFIG_DIR / f"node-gpu{device}.key"

    saved = {} if args.reset else _load_config(cfg_file)
    url = (args.url or saved.get("url") or "").strip().rstrip("/")
    token = (args.key or "").strip()
    if not token and not args.reset and key_file.is_file():
        token = key_file.read_text(encoding="utf-8").strip()
    blender = (args.blender or saved.get("blender") or "").strip()
    label = (args.label or saved.get("label") or "").strip()

    print("==========================================")
    print("  Blender 渲染农场 · Windows NVIDIA 节点")
    print("==========================================")

    if not url:
        url = _prompt("请输入 Linux 主控机地址（如 http://192.168.1.20:8765）")
    if not token:
        token = _prompt("请粘贴 Linux 管理端生成的节点密钥（rf_...）")
    if not url or not token:
        print("地址或密钥不能为空。", file=sys.stderr)
        return 1
    if "://" not in url:
        url = "http://" + url
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError:
        print("主控机端口格式无效，请填写如 http://192.168.1.20:8765 的服务根地址。", file=sys.stderr)
        return 1
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.netloc.endswith(":")
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        print("主控机地址格式无效，请填写如 http://192.168.1.20:8765 的服务根地址。", file=sys.stderr)
        return 1
    url = url.rstrip("/")

    key_file.write_text(token + "\n", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(key_file, 0o600)
    cfg_file.write_text(
        json.dumps(
            {"url": url, "device": device, "blender": blender, "label": label},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    worker_args = [
        "--native",
        "--blender-only",
        "--url",
        url,
        "--gpu",
        "LOCAL",
        "--device",
        str(device),
        "--key-file",
        str(key_file),
    ]
    if url.startswith("http://"):
        worker_args.append("--allow-lan-http")
    if blender:
        worker_args += ["--blender", blender]
    if label:
        worker_args += ["--label", label]

    print(f"连接地址: {url}  |  GPU 索引: {device}", flush=True)
    print("按 Ctrl+C 可随时停止节点。\n", flush=True)

    if FROZEN:
        from farm.worker import main as worker_main

        if hasattr(signal, "SIGTERM"):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        sys.argv = [sys.argv[0], *worker_args]
        worker_main()
        return 0

    argv = [sys.executable, "-P", "-m", "farm.worker", *worker_args]
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run(argv, cwd=ROOT, env=env, check=False).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已停止 Windows 渲染节点。")
