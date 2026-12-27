"""Standalone Windows NVIDIA Blender render node (GUI + resilient supervisor, compiled as render-node.exe).

Zero CMD/BAT/PowerShell/Python dependencies on Windows sub-computers:
- Native dark-mode Windows GUI window (no black terminal box).
- Auto-installs into %USERPROFILE%\\render-node and registers Windows Startup auto-launch.
- Auto-detects Blender 4.2+ (or downloads, SHA-256 verifies, and extracts portable Blender 5.2.4).
- Auto-enrolls with the LAN coordinator using a persistent machine-id (no manual key copy).
- Auto-cleans local temp/work directories on startup, periodically, and on remote command.
- Runs an auto-reconnecting, crash-resilient supervisor controlled remotely by the main computer.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

FROZEN = bool(getattr(sys, "frozen", False))
DEFAULT_URL = "http://192.168.10.132:8765"
BLENDER_VERSION = "5.2.4"
BLENDER_RELEASES = {
    "x64": (
        f"https://download.blender.org/release/Blender5.2/blender-{BLENDER_VERSION}-windows-x64.zip",
        "bbd78f8931dc940444da4ff2983374930f9f5c092ae0e330588e9760bb9d967c",
    ),
    "arm64": (
        f"https://download.blender.org/release/Blender5.2/blender-{BLENDER_VERSION}-windows-arm64.zip",
        "7e5227cbea71e06dd19b1b564640768d4517b097a3115d800c92eccaae39a992",
    ),
}
INSTALL_DIR = Path.home() / "render-node"
ROOT = INSTALL_DIR if FROZEN else Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / ".win-node"
WORK_DIR = ROOT / ".work"
LOG_DIR = CONFIG_DIR / "logs"


def _no_window_flag() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _configure_stdio() -> None:
    # In PyInstaller --windowed builds on Windows, sys.stdout/sys.stderr can be None.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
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


def _validate_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError:
        return ""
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
        return ""
    return url.rstrip("/")


def _sidecar_url() -> str:
    candidates = [CONFIG_DIR / "farm-url.txt"]
    if FROZEN:
        candidates.insert(0, Path(sys.executable).resolve().parent / "farm-url.txt")
    for p in candidates:
        if p.is_file():
            url = _validate_url(p.read_text(encoding="utf-8", errors="ignore").strip())
            if url:
                return url
    return ""


def _machine_id() -> str:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    id_file = CONFIG_DIR / "machine-id.txt"
    if id_file.is_file():
        val = id_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
        if re.fullmatch(r"[0-9a-f]{6}", val):
            return val
    val = secrets.token_hex(3)
    id_file.write_text(val, encoding="utf-8")
    return val


def _default_node_name(device: int) -> str:
    host = re.sub(r"[^A-Za-z0-9_-]+", "-", socket.gethostname().split(".")[0]).strip("-") or "pc"
    suffix = f"-{_machine_id()}-gpu{device}"
    max_host = 48 - len("win-") - len(suffix)
    return f"win-{host[:max_host].rstrip('-')}{suffix}"[:48]


def _autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    with contextlib.suppress(OSError, ImportError):
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ
        ) as k:
            val, _ = winreg.QueryValueEx(k, "RenderFarmNode")
            return bool(str(val).strip())
    return False


def _set_autostart(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    run_key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    value_name = "RenderFarmNode"
    if not enabled:
        with contextlib.suppress(OSError), winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, run_key_path, 0, winreg.KEY_SET_VALUE
        ) as k:
            winreg.DeleteValue(k, value_name)
        return False
    target = INSTALL_DIR / "render-node.exe"
    exe = target if target.is_file() else Path(os.path.abspath(sys.executable))
    with contextlib.suppress(OSError), winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, run_key_path, 0, winreg.KEY_SET_VALUE
    ) as k:
        winreg.SetValueEx(k, value_name, 0, winreg.REG_SZ, f'"{exe}"')
        return True
    return False


def _install_self_and_autostart(*, disable: bool = False) -> tuple[Path | None, bool]:
    """Install render-node.exe into %USERPROFILE%\\render-node and register Windows boot auto-start."""
    if sys.platform != "win32":
        return None, False
    if disable:
        _set_autostart(False)
        print("已取消开机自动启动。", flush=True)
        return None, False
    if not FROZEN:
        return None, False
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    target = INSTALL_DIR / "render-node.exe"
    current = Path(os.path.abspath(sys.executable))
    copied = False
    if os.path.normcase(str(current)) != os.path.normcase(str(target)):
        with contextlib.suppress(OSError):
            shutil.copy2(current, target)
            copied = True
    _set_autostart(True)
    if copied and target.is_file():
        from farm.worker import _clean_pyinstaller_env

        with contextlib.suppress(OSError):
            subprocess.Popen(
                [str(target), *sys.argv[1:]],
                cwd=INSTALL_DIR,
                env=_clean_pyinstaller_env(),
            )
            return target, True
    return target if target.is_file() else current, False


def _acquire_single_instance(device: int):
    """Ensure only one GUI instance runs per GPU index on Windows."""
    if sys.platform != "win32":
        return None
    with contextlib.suppress(Exception):
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, f"Local\\RenderFarmNodeGUI_GPU{device}")
        if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        return handle
    return None


def _blender_info(exe: Path) -> tuple[int, str, Path] | None:
    if not exe.is_file():
        return None
    try:
        kwargs = {"creationflags": _no_window_flag()} if sys.platform == "win32" else {}
        res = subprocess.run(
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first = (res.stdout or "").splitlines()
    if not first:
        return None
    m = re.search(r"Blender\s+(\d+)\.(\d+)(?:\.(\d+))?", first[0])
    if not m:
        return None
    major, minor, patch = int(m[1]), int(m[2]), int(m[3] or 0)
    if major < 4 or (major == 4 and minor < 2):
        return None
    return (major * 10000 + minor * 100 + patch, first[0].strip(), exe.resolve())


def _find_installed_blender(explicit: str = "") -> tuple[str, Path] | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    managed = INSTALL_DIR / "blender"
    if managed.is_dir():
        candidates.extend(managed.glob("*/blender.exe"))
        candidates.extend(managed.glob("blender.exe"))
    found_in_path = shutil.which("blender")
    if found_in_path:
        candidates.append(Path(found_in_path))
    if sys.platform == "win32":
        with contextlib.suppress(OSError, ImportError):
            import winreg

            with contextlib.suppress(OSError), winreg.OpenKey(
                winreg.HKEY_CLASSES_ROOT, r"blendfile\shell\open\command"
            ) as k:
                val, _ = winreg.QueryValueEx(k, "")
                m = re.search(r'"([^"]+blender\.exe)"', str(val), re.IGNORECASE)
                if m:
                    candidates.append(Path(m[1]))
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                with contextlib.suppress(OSError), winreg.OpenKey(
                    hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
                ) as root_key:
                    i = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(root_key, i)
                            i += 1
                        except OSError:
                            break
                        with contextlib.suppress(OSError), winreg.OpenKey(root_key, sub_name) as sk:
                            dn, _ = winreg.QueryValueEx(sk, "DisplayName")
                            if "blender" in str(dn).lower():
                                loc, _ = winreg.QueryValueEx(sk, "InstallLocation")
                                if loc:
                                    candidates.append(Path(str(loc)) / "blender.exe")
        for root in (
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Blender Foundation",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Blender Foundation",
            Path(r"D:\Program Files\Blender Foundation"),
            Path(r"D:\Blender Foundation"),
            Path(r"E:\Program Files\Blender Foundation"),
            Path(r"E:\Blender Foundation"),
        ):
            if root.is_dir():
                candidates.extend(root.glob("Blender*/blender.exe"))
    seen: set[str] = set()
    valid: list[tuple[int, str, Path]] = []
    for p in candidates:
        if not p.is_file():
            continue
        key = str(p.resolve()).lower()
        if key in seen:
            continue
        seen.add(key)
        info = _blender_info(p)
        if info:
            valid.append(info)
    if not valid:
        return None
    valid.sort(key=lambda x: x[0], reverse=True)
    return valid[0][1], valid[0][2]


def _install_portable_blender(log) -> tuple[str, Path]:
    """Download, verify SHA-256, and extract official portable Blender 5.2.4 on Windows."""
    import httpx

    arch = "arm64" if "arm" in platform.machine().lower() else "x64"
    url, expected_sha = BLENDER_RELEASES[arch]
    blender_root = INSTALL_DIR / "blender"
    blender_root.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = WORK_DIR / f"blender-{BLENDER_VERSION}-{secrets.token_hex(4)}.zip"
    log(f"未检测到 Blender 4.2+，正在自动下载官方便携版 Blender {BLENDER_VERSION}…")
    log(f"下载地址：{url}")
    proxy = None
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(var, "").strip()
        if val.startswith(("http://", "https://")):
            proxy = val
            break
    try:
        h = hashlib.sha256()
        with (
            httpx.Client(follow_redirects=True, timeout=120, trust_env=False, proxy=proxy) as client,
            client.stream("GET", url) as r,
        ):
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            done = 0
            last_pct = -5
            with zip_path.open("wb") as f:
                for chunk in r.iter_bytes(1024 * 1024):
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if total > 0:
                        pct = int(done * 100 / total)
                        if pct >= last_pct + 5:
                            last_pct = pct
                            log(f"  下载进度：{pct}% ({done / (1024 * 1024):.1f} MB)")
        actual_sha = h.hexdigest().lower()
        if actual_sha != expected_sha:
            raise RuntimeError(f"Blender SHA-256 校验失败（期望 {expected_sha}，实际 {actual_sha}）")
        log("SHA-256 校验通过，正在解压 Blender…")
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(blender_root)
        found = _find_installed_blender()
        if not found:
            raise RuntimeError("解压后未找到可执行的 blender.exe")
        log(f"Blender 自动配置完成：{found[0]} ({found[1]})")
        return found
    finally:
        zip_path.unlink(missing_ok=True)


def _report_failure(url: str, step: str, message: str, detail: str = "", gpu: str = "", blender: str = "") -> None:
    if not url:
        return
    with contextlib.suppress(Exception):
        import httpx

        with httpx.Client(base_url=url, trust_env=False, timeout=6) as c:
            c.post(
                "/windows/report",
                json={
                    "hostname": socket.gethostname(),
                    "step": step,
                    "status": "failed",
                    "message": message[:2000],
                    "detail": detail[:4000],
                    "gpu": gpu[:200],
                    "blender": blender[:200],
                    "source": "script",
                },
            )


def _enroll_token(url: str, node_name: str, log) -> str:
    import httpx

    with httpx.Client(base_url=url, trust_env=False, timeout=10) as c:
        r = c.post("/windows/enroll", json={"name": node_name})
        r.raise_for_status()
        data = r.json()
        token = str(data.get("token", "")).strip()
        if not token.startswith("rf_"):
            raise RuntimeError("主控机未返回有效节点密钥")
        log(f"已向主控机自动注册节点：{data.get('name', node_name)}")
        return token


def _wait_for_coordinator(url: str) -> bool:
    import httpx

    with httpx.Client(base_url=url, trust_env=False, timeout=5) as c:
        try:
            r = c.get("/healthz")
            return r.status_code == 200 and r.json().get("ok") is True
        except (httpx.HTTPError, ValueError):
            return False


class NodeSupervisor:
    """Runs setup, auto-enroll, and resilient worker child process; drives either GUI or CLI."""

    def __init__(self, args, url: str, gui=None):
        self.args = args
        self.url = url
        self.gui = gui
        self.device = args.device if args.device is not None else 0
        self.cfg_file = CONFIG_DIR / f"node-gpu{self.device}.json"
        self.key_file = CONFIG_DIR / f"node-gpu{self.device}.key"
        self._stop = threading.Event()
        self._restart_req = threading.Event()
        self._url_changed = threading.Event()
        self._proc_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

    def log(self, text: str) -> None:
        if self.gui is not None:
            self.gui.emit_log(text)
        else:
            print(text, flush=True)

    def info(self, **kwargs) -> None:
        if self.gui is not None:
            self.gui.emit_info(**kwargs)

    def set_status(self, status: str, job: str | None = None) -> None:
        if self.gui is not None:
            self.gui.emit_status(status, job)

    def _terminate_child(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if sys.platform == "win32":
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    timeout=8,
                    capture_output=True,
                    check=False,
                    creationflags=_no_window_flag(),
                )
        with contextlib.suppress(OSError):
            proc.terminate()

    def request_stop(self) -> None:
        self._stop.set()
        self._terminate_child()

    def request_restart(self) -> None:
        self.log("手动触发节点重启…")
        self._restart_req.set()
        self._terminate_child()

    def request_cleanup(self) -> None:
        from farm.worker import _disk_free_gb, cleanup_local_storage

        removed, freed = cleanup_local_storage(WORK_DIR, LOG_DIR, max_age_sec=0)
        free_gb = _disk_free_gb(WORK_DIR)
        self.info(disk_free_gb=free_gb)
        self.log(f"手动清理本地目录完成：移除 {removed} 项，释放 {freed / (1024 * 1024):.1f} MB，磁盘剩余 {free_gb:.1f} GB")

    def change_url(self, raw_url: str) -> None:
        valid = _validate_url(raw_url)
        if not valid:
            self.log(f"地址格式无效：{raw_url}（应如 http://192.168.10.132:8765）")
            return
        self.url = valid
        self.key_file.unlink(missing_ok=True)
        self.info(url=self.url)
        self.log(f"已切换主控地址为：{self.url}，正在重新注册并连接…")
        self._url_changed.set()
        self._restart_req.set()
        self._terminate_child()

    def run(self) -> int:
        from farm.render import detect_nvidia_gpu
        from farm.worker import (
            RESTART_EXIT_CODE,
            STOP_EXIT_CODE,
            UPDATE_EXIT_CODE,
            _clean_pyinstaller_env,
            _disk_free_gb,
            cleanup_local_storage,
        )

        saved = {} if self.args.reset else _load_config(self.cfg_file)
        node_name = saved.get("node_name") or _default_node_name(self.device)
        self.info(url=self.url, node_name=node_name, disk_free_gb=_disk_free_gb(WORK_DIR))
        self.log(f"主控地址：{self.url}  |  GPU 索引：{self.device}  |  节点：{node_name}")

        # 1. Startup local directory cleanup
        removed, freed = cleanup_local_storage(WORK_DIR, LOG_DIR)
        if removed:
            self.log(f"启动自动清理本地残留：{removed} 项（释放 {freed / (1024 * 1024):.1f} MB）")
            self.info(disk_free_gb=_disk_free_gb(WORK_DIR))

        # 2. Check NVIDIA GPU
        gpu_model = detect_nvidia_gpu(self.device)
        if not gpu_model and sys.platform == "win32":
            msg = f"未检测到索引 {self.device} 的 NVIDIA 显卡，请检查显卡驱动。"
            self.log(msg)
            self.set_status("error")
            _report_failure(self.url, "检查 NVIDIA 显卡", msg)
            return 1
        self.info(gpu=f"{gpu_model} · GPU {self.device}" if gpu_model else f"GPU {self.device}")
        if gpu_model:
            self.log(f"检测到显卡：{gpu_model}")

        # 3. Auto-detect or auto-install portable Blender 5.2.4
        blender_hint = (self.args.blender or saved.get("blender") or "").strip()
        found_blender = _find_installed_blender(blender_hint)
        if not found_blender and sys.platform == "win32":
            try:
                found_blender = _install_portable_blender(self.log)
            except Exception as exc:  # noqa: BLE001
                msg = f"自动下载或安装 Blender {BLENDER_VERSION} 失败：{exc}"
                self.log(msg)
                self.set_status("error")
                _report_failure(self.url, "自动配置 Blender", msg, gpu=gpu_model)
                return 1
        blender_ver = found_blender[0] if found_blender else ""
        blender_path = str(found_blender[1]) if found_blender else blender_hint
        self.info(blender=blender_ver or "系统 Blender")
        if blender_ver:
            self.log(f"Blender 就绪：{blender_ver} ({blender_path})")

        # 4. Outer loop supports changing coordinator URL live without restarting exe
        label = (self.args.label or saved.get("label") or "").strip()
        while not self._stop.is_set():
            self._url_changed.clear()
            self.set_status("connecting")
            token = (self.args.key or "").strip()
            if not token and not self.args.reset and self.key_file.is_file():
                token = self.key_file.read_text(encoding="utf-8", errors="ignore").strip()

            wait_delay = 3
            while not token and not self._stop.is_set():
                if not _wait_for_coordinator(self.url):
                    self.log(f"等待主控机上线（{self.url}），{wait_delay}s 后自动重试…")
                    if self._stop.wait(wait_delay):
                        return 0
                    wait_delay = min(30, wait_delay * 2)
                    continue
                try:
                    token = _enroll_token(self.url, node_name, self.log)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"自动注册失败（{exc}），{wait_delay}s 后重试…")
                    if self._stop.wait(wait_delay):
                        return 0
                    wait_delay = min(30, wait_delay * 2)

            if self._stop.is_set():
                return 0

            self.key_file.write_text(token + "\n", encoding="utf-8")
            if sys.platform != "win32":
                os.chmod(self.key_file, 0o600)
            self.cfg_file.write_text(
                json.dumps(
                    {
                        "url": self.url,
                        "device": self.device,
                        "blender": blender_path,
                        "label": label,
                        "node_name": node_name,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            worker_args = [
                "--native",
                "--blender-only",
                "--auto-enroll",
                "--node-name",
                node_name,
                "--work-dir",
                str(WORK_DIR),
                "--log-dir",
                str(LOG_DIR),
                "--url",
                self.url,
                "--gpu",
                "LOCAL",
                "--device",
                str(self.device),
                "--key-file",
                str(self.key_file),
            ]
            if self.url.startswith("http://"):
                worker_args.append("--allow-lan-http")
            if blender_path:
                worker_args += ["--blender", blender_path]
            if label:
                worker_args += ["--label", label]

            self.log("节点已接入主控远程托管（支持自动重连、自动清理与主控远程启停/更新）。")

            # 5. Resilient child worker supervisor loop
            restart_delay = 5
            while not self._stop.is_set() and not self._url_changed.is_set():
                self._restart_req.clear()
                if FROZEN:
                    argv = [sys.executable, "--run-worker", *worker_args]
                    env = _clean_pyinstaller_env()
                else:
                    argv = [sys.executable, "-P", "-m", "farm.worker", *worker_args]
                    env = dict(os.environ, PYTHONPATH=str(ROOT))
                env["PYTHONUNBUFFERED"] = "1"
                kwargs: dict = {
                    "cwd": ROOT,
                    "env": env,
                    "stdin": subprocess.DEVNULL,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if sys.platform == "win32":
                    kwargs["creationflags"] = _no_window_flag()

                proc = subprocess.Popen(argv, **kwargs)
                with self._proc_lock:
                    self._proc = proc
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    self.log(raw_line.rstrip())
                    if "完成 " in raw_line or "已清理" in raw_line:
                        self.info(disk_free_gb=_disk_free_gb(WORK_DIR))
                code = proc.wait()
                with self._proc_lock:
                    self._proc = None

                if self._stop.is_set():
                    return 0
                if self._url_changed.is_set():
                    break
                if self._restart_req.is_set():
                    self.log("正在重新启动节点…")
                    restart_delay = 5
                    time.sleep(1)
                    continue
                if code in (0, STOP_EXIT_CODE, UPDATE_EXIT_CODE):
                    if self.gui is not None:
                        self.gui.emit_exit("update" if code == UPDATE_EXIT_CODE else "stop")
                    return 0
                if code == RESTART_EXIT_CODE:
                    self.log("收到主控重启指令，2 秒后重新上线…")
                    restart_delay = 5
                    if self._stop.wait(2):
                        return 0
                    continue
                msg = f"渲染节点异常退出（退出码 {code}），{restart_delay} 秒后自动重启并清理本地残留。"
                self.log(msg)
                self.set_status("reconnecting", "")
                cleanup_local_storage(WORK_DIR, LOG_DIR)
                self.info(disk_free_gb=_disk_free_gb(WORK_DIR))
                _report_failure(self.url, "运行节点守护重启", msg, gpu=gpu_model, blender=blender_ver)
                if self._stop.wait(restart_delay):
                    return 0
                restart_delay = min(30, restart_delay * 2)
        return 0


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

    parser = argparse.ArgumentParser(description="Blender 局域网渲染节点（Windows 原生 NVIDIA GUI 版）")
    parser.add_argument("--url", help=f"主控机地址（默认 {DEFAULT_URL}）")
    parser.add_argument("--key", help="手动指定节点密钥（同网段留空自动注册）")
    parser.add_argument("--device", type=int, default=None, help="NVIDIA GPU 索引（默认 0）")
    parser.add_argument("--blender", help="手动指定 blender.exe 路径（留空自动识别或安装）")
    parser.add_argument("--label", help="节点显示名称（留空自动识别主机名与显卡型号）")
    parser.add_argument("--reset", action="store_true", help="重新配置地址与密钥")
    parser.add_argument("--no-install", action="store_true", help="不写入本机安装目录与开机自启")
    parser.add_argument("--uninstall-autostart", action="store_true", help="取消开机自动启动并退出")
    parser.add_argument("--cli", action="store_true", help="强制以纯命令行模式运行（不启动 GUI 窗口）")
    args = parser.parse_args()

    if args.uninstall_autostart:
        _install_self_and_autostart(disable=True)
        return 0

    _ensure_httpx()
    from farm.worker import WORKER_VERSION, _configure_windows_runtime

    _configure_windows_runtime()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    if not args.no_install:
        _, handed_off = _install_self_and_autostart()
        if handed_off:
            return 0

    device = args.device if args.device is not None else 0
    cfg_file = CONFIG_DIR / f"node-gpu{device}.json"
    saved = {} if args.reset else _load_config(cfg_file)
    raw_url = args.url or saved.get("url") or _sidecar_url() or DEFAULT_URL
    url = _validate_url(raw_url)
    if args.reset and not args.url:
        entered = _prompt("请输入主控机地址", url or DEFAULT_URL)
        url = _validate_url(entered)
    if not url:
        print("主控机地址无效，请填写如 http://192.168.10.132:8765 的服务根地址。", file=sys.stderr)
        return 1

    use_gui = not args.cli and (sys.platform == "win32" or bool(os.environ.get("DISPLAY")))
    if use_gui:
        try:
            from windows.node_gui import NodeGUI
        except Exception:  # noqa: BLE001
            use_gui = False

    if use_gui:
        mutex = _acquire_single_instance(device)
        if mutex is False:
            with contextlib.suppress(Exception):
                import tkinter as tk
                from tkinter import messagebox

                r = tk.Tk()
                r.withdraw()
                messagebox.showinfo("Blender 渲染节点", f"GPU {device} 的渲染节点已在运行中，请查看任务栏窗口。")
                r.destroy()
            return 0

        sup_holder: list[NodeSupervisor] = []

        gui = NodeGUI(
            version=WORKER_VERSION,
            initial_url=url,
            device=device,
            autostart=_autostart_enabled(),
            on_cleanup=lambda: sup_holder and threading.Thread(target=sup_holder[0].request_cleanup, daemon=True).start(),
            on_restart=lambda: sup_holder and threading.Thread(target=sup_holder[0].request_restart, daemon=True).start(),
            on_toggle_autostart=lambda on: (
                _set_autostart(on),
                gui.emit_log("已开启 Windows 开机自动启动。" if on else "已取消 Windows 开机自动启动。"),
            ),
            on_change_url=lambda u: sup_holder and threading.Thread(target=sup_holder[0].change_url, args=(u,), daemon=True).start(),
            on_exit=lambda: sup_holder and sup_holder[0].request_stop(),
        )
        supervisor = NodeSupervisor(args, url, gui=gui)
        sup_holder.append(supervisor)
        worker_thread = threading.Thread(target=supervisor.run, daemon=True)
        worker_thread.start()
        gui.run()
        supervisor.request_stop()
        return 0

    if hasattr(signal, "SIGTERM"):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))

    supervisor = NodeSupervisor(args, url, gui=None)
    return supervisor.run()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n已停止渲染节点。")
