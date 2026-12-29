"""Outbound-only worker with remote control, auto-reconnect, and local directory auto-cleanup."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .render import (
    DEVICES,
    GIB,
    KINDS,
    LOCAL_GPU,
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    _binary,
    detect_nvidia_gpu,
    is_sequence,
    validate,
)

WORKER_VERSION = "0.3.4"
IMAGE = "render-node:1"
JOB_TIMEOUT = 12 * 3600
CLEANUP_INTERVAL = 1800  # Periodic local work-dir sweep every 30 minutes when idle.
RESTART_EXIT_CODE = 75
UPDATE_EXIT_CODE = 76
STOP_EXIT_CODE = 77


def _is_native(args) -> bool:
    return bool(getattr(args, "demo", False) or getattr(args, "native", False))


def command(args, kind, folder=None, job=None, container=None):
    probe = folder is None
    if _is_native(args):
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--run-render"]
        else:
            cmd = [sys.executable, "-P", "-m", "farm.render"]
        work = folder
    else:
        cmd = [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory=12g",
            "--cpus=4",
            "--pids-limit=384",
            "--ulimit",
            f"fsize={MAX_OUTPUT_BYTES}:{MAX_OUTPUT_BYTES}",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=1g",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "-e",
            "HOME=/tmp",
            "--log-driver=none",
        ]
        if args.gpu != "CPU":
            cmd.extend(
                [
                    "--gpus",
                    f"device={args.device}",
                    "-e",
                    "NVIDIA_DRIVER_CAPABILITIES=compute,utility,video,graphics",
                ]
            )
        if not probe:
            cmd += ["--name", container, "-v", f"{folder}/in:/data/in:ro", "-v", f"{folder}/out:/data/out:rw"]
        cmd.append(IMAGE)
        work = Path("/data")
    cmd += [kind, "--gpu", args.gpu]
    if probe:
        return [*cmd, "--check"]
    ext = "mp4" if kind == "ffmpeg" else "blend"
    result = "mp4" if kind == "ffmpeg" else ("zip" if is_sequence(job["options"]) else "png")
    return [
        *cmd,
        "--options",
        json.dumps(job["options"]),
        str(work / "in" / f"input.{ext}"),
        str(work / "out" / f"output.{result}"),
    ]


def _worker_env(args) -> dict[str, str]:
    env = dict(os.environ)
    if _is_native(args) and args.gpu != "CPU":
        env["CUDA_VISIBLE_DEVICES"] = str(args.device)
        env["FARM_GPU_INDEX"] = str(args.device)
        env.setdefault("FARM_GPU_CACHE", str(Path.home() / ".cache" / "render-farm-gpu"))
    if getattr(args, "blender", None):
        env["BLENDER_BIN"] = str(Path(args.blender).expanduser().resolve())
    return env


def _dir_size(path: Path) -> int:
    total = 0
    if path.is_file() or path.is_symlink():
        with contextlib.suppress(OSError):
            return path.stat().st_size
        return 0
    for root, _, files in os.walk(path):
        for fn in files:
            with contextlib.suppress(OSError):
                total += (Path(root) / fn).stat().st_size
    return total


def cleanup_local_storage(
    work_root: Path,
    log_dir: Path | None = None,
    *,
    max_age_sec: float = 0.0,
) -> tuple[int, int]:
    """Remove stale job temp folders and expired logs; returns (removed_count, freed_bytes)."""
    now = time.time()
    removed = 0
    freed = 0
    if work_root.is_dir():
        for entry in list(work_root.iterdir()):
            if not (
                entry.name.startswith(("job-", "tmp", "update-"))
                or entry.suffix in {".tmp", ".part", ".zip", ".cmd"}
            ):
                continue
            try:
                if max_age_sec > 0 and now - entry.stat().st_mtime < max_age_sec:
                    continue
                size = _dir_size(entry)
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=False)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
                freed += size
            except OSError:
                continue
    if log_dir and log_dir.is_dir():
        logs = sorted(
            (p for p in log_dir.glob("*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for idx, p in enumerate(logs):
            try:
                if idx >= 10 or now - p.stat().st_mtime > 7 * 86400:
                    size = p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed += 1
                    freed += size
            except OSError:
                continue
    return removed, freed


def _disk_free_gb(path: Path) -> float:
    try:
        target = path if path.exists() else Path.home()
        return round(shutil.disk_usage(target).free / GIB, 2)
    except OSError:
        return 0.0


def _no_window_flag() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _detect_blender_version(env: dict[str, str]) -> str:
    try:
        override = env.get("BLENDER_BIN", "")
        exe = override if (override and os.path.isfile(override)) else _binary("blender")
        kwargs = {"creationflags": _no_window_flag()} if sys.platform == "win32" else {}
        res = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=15,
            check=False,
            **kwargs,
        )
        first = (res.stdout or "").splitlines()
        return first[0].strip()[:120] if first else ""
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return ""


def _kill_tree(proc, container, use_docker):
    if proc.poll() is not None:
        return
    if use_docker:
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            subprocess.run(["docker", "rm", "-f", container], timeout=12, capture_output=True, check=False)
    if sys.platform == "win32":
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                timeout=12,
                capture_output=True,
                check=False,
                creationflags=_no_window_flag(),
            )
        with contextlib.suppress(OSError):
            proc.kill()
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=10)


def render_one(args, job, directory, lost):
    name = "farm-" + secrets.token_hex(12)
    cmd = command(args, job["kind"], directory, job, name)
    kwargs = {"stdin": subprocess.DEVNULL, "env": _worker_env(args)}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _no_window_flag()
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stop = time.monotonic() + JOB_TIMEOUT
        while proc.poll() is None:
            if lost.wait(0.5):
                return "transfer"
            if time.monotonic() >= stop:
                return "timeout"
        return None if proc.returncode == 0 else "render"
    finally:
        _kill_tree(proc, name, not _is_native(args))


@contextlib.contextmanager
def heartbeat(client, base, headers):
    done, lost = threading.Event(), threading.Event()

    def pulse():
        last = time.monotonic()
        while not done.wait(12):
            try:
                r = client.post(base + "/renew", headers=headers, timeout=8)
                if r.status_code in {401, 403, 409}:
                    break
                r.raise_for_status()
                last = time.monotonic()
            except httpx.HTTPError:
                if time.monotonic() - last > 55:
                    break
        if not done.is_set():
            lost.set()

    thread = threading.Thread(target=pulse, daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        done.set()
        thread.join(timeout=10)


def _iter_file(handle, chunk_size: int = 1024 * 1024):
    while chunk := handle.read(chunk_size):
        yield chunk


def process(client, args, job, work_root: Path | None = None):
    if (
        not isinstance(job, dict)
        or not re.fullmatch("[0-9a-f]{32}", str(job.get("id", "")))
        or not isinstance(job.get("lease"), str)
        or type(job.get("input_bytes")) is not int
        or not 0 < job["input_bytes"] <= MAX_INPUT_BYTES
    ):
        raise ValueError("调度器返回了无效的任务")
    base = "/internal/" + job["id"]
    headers = {"X-Lease": job["lease"]}
    try:
        validate(job["kind"], job["options"], args.gpu)
    except ValueError as exc:
        print("任务参数不受此节点支持：", exc, file=sys.stderr)
        client.post(base + "/fail", headers=headers, params={"code": "render"}).raise_for_status()
        return
    started = time.monotonic()
    print(f"开始 {job['id'][:8]} · {job['kind']} · {args.gpu}", flush=True)
    tmp_parent = str(work_root) if (work_root and work_root.is_dir()) else None
    with (
        heartbeat(client, base, headers) as lost,
        tempfile.TemporaryDirectory(prefix="job-", dir=tmp_parent) as tmp,
    ):
        folder = Path(tmp).resolve()
        (folder / "in").mkdir()
        (folder / "out").mkdir()
        source = folder / "in" / ("input.mp4" if job["kind"] == "ffmpeg" else "input.blend")
        out_ext = "mp4" if job["kind"] == "ffmpeg" else ("zip" if is_sequence(job["options"]) else "png")
        dest = folder / "out" / f"output.{out_ext}"
        error = "transfer"
        try:
            transfer_timeout = httpx.Timeout(60.0, read=300.0, write=300.0)
            with (
                client.stream("GET", base + "/source", headers=headers, timeout=transfer_timeout) as r,
                source.open("xb") as f,
            ):
                r.raise_for_status()
                for chunk in r.iter_bytes(1024**2):
                    if lost.is_set():
                        return False
                    if f.tell() + len(chunk) > job["input_bytes"]:
                        raise ValueError("无效输入长度")
                    f.write(chunk)
            if source.stat().st_size != job["input_bytes"]:
                raise ValueError("输入传输不完整")
            error = render_one(args, job, folder, lost)
            if not error and not lost.is_set():
                if dest.is_symlink() or not dest.is_file() or not dest.stat().st_size:
                    error = "render"
                elif dest.stat().st_size > MAX_OUTPUT_BYTES:
                    error = "large"
                else:
                    with dest.open("rb") as f:
                        client.put(
                            base + "/result",
                            content=_iter_file(f),
                            headers={
                                **headers,
                                "Content-Type": "application/octet-stream",
                                "Content-Length": str(dest.stat().st_size),
                            },
                            timeout=transfer_timeout,
                        ).raise_for_status()
                    elapsed = time.monotonic() - started
                    print(f"完成 {job['id'][:8]}（用时 {elapsed:.1f}s）", flush=True)
                    return True
        except (httpx.HTTPError, OSError, ValueError) as exc:
            error = "transfer"
            print("任务传输异常", type(exc).__name__, file=sys.stderr)
        if not lost.is_set():
            client.post(base + "/fail", headers=headers, params={"code": error}).raise_for_status()
        return False


def _detect_label(args) -> str:
    if getattr(args, "label", ""):
        return args.label.strip()[:96]
    host = socket.gethostname().split(".")[0][:32]
    model = ""
    if _is_native(args) and args.gpu != "CPU":
        model = detect_nvidia_gpu(args.device)
    if model:
        short = re.sub(r"^NVIDIA\s+(GeForce\s+)?", "", model, flags=re.IGNORECASE).strip()
        return f"{host} · {short}"[:96]
    return f"{host} · {args.gpu}"[:96]


def _platform_tag() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _configure_windows_runtime() -> None:
    """Prevent Windows idle sleep and console QuickEdit freezes from dropping worker heartbeats."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
        # Disable QuickEdit mode on stdin handle so accidental clicks don't freeze the worker.
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if handle and kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            new_mode = (mode.value & ~0x0040) | 0x0080  # clear ENABLE_QUICK_EDIT_MODE, set EXTENDED_FLAGS
            kernel32.SetConsoleMode(handle, new_mode)


def _clean_pyinstaller_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip PyInstaller bootloader env vars so relaunched onefile EXEs unpack cleanly."""
    env = dict(os.environ if base_env is None else base_env)
    for k in list(env):
        upper = k.upper()
        if upper.startswith(("_PYI_", "_MEIPASS")):
            env.pop(k, None)
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass and "PATH" in env:
        parts = [p for p in env["PATH"].split(os.pathsep) if p and os.path.normcase(p) != os.path.normcase(meipass)]
        env["PATH"] = os.pathsep.join(parts)
    return env


def _win_plain_path(path: Path) -> str:
    return os.path.abspath(str(path)).removeprefix("\\\\?\\")


def _build_windows_updater_script(staged: Path, target_exe: Path) -> str:
    staged_s = _win_plain_path(staged)
    target_s = _win_plain_path(target_exe)
    target_dir = _win_plain_path(target_exe.parent)
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        f'cd /d "{target_dir}"',
        "ping -n 3 127.0.0.1 >nul",
        "set tries=0",
        ":retry",
        f'move /Y "{staged_s}" "{target_s}" >nul 2>&1',
        "if errorlevel 1 (",
        "  set /a tries+=1",
        "  if %tries% GEQ 4 taskkill /F /IM render-node.exe >nul 2>&1",
        "  if %tries% LSS 15 (",
        "    ping -n 2 127.0.0.1 >nul",
        "    goto retry",
        "  )",
        ")",
        f'start "" /D "{target_dir}" "{target_s}"',
        'del /f /q "%~f0" >nul 2>&1',
    ]
    return "\r\n".join(lines) + "\r\n"


def _perform_self_update(client: httpx.Client, work_root: Path) -> tuple[bool, str]:
    """Download latest render-node.exe from coordinator, verify SHA-256, and schedule swap+relaunch."""
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return False, "当前非 Windows 独立 EXE 模式，无法执行远程自更新"
    try:
        info = client.get("/windows/exe-info", timeout=15).raise_for_status().json()
        if not info.get("available") or not info.get("sha256"):
            return False, "主控机尚未缓存新版 render-node.exe"
        expected_sha = str(info["sha256"]).lower()
        current_exe = Path(_win_plain_path(Path(sys.executable)))
        work_root.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(4)
        staged = work_root / f"update-{token}.exe"
        h = hashlib.sha256()
        with client.stream("GET", "/windows/render-node.exe", timeout=180) as r, staged.open("wb") as f:
            r.raise_for_status()
            first = True
            for chunk in r.iter_bytes(1024 * 1024):
                if first:
                    if not chunk.startswith(b"MZ"):
                        raise ValueError("下载的文件不是有效的 Windows EXE")
                    first = False
                h.update(chunk)
                f.write(chunk)
        if h.hexdigest().lower() != expected_sha:
            staged.unlink(missing_ok=True)
            return False, "下载的 render-node.exe SHA-256 校验失败"
        # Write a dedicated .cmd file to avoid Windows subprocess quote-escaping bugs,
        # and launch with cleaned PyInstaller env vars so the relaunched onefile EXE unpacks cleanly.
        updater_cmd = work_root / f"update-{token}.cmd"
        updater_cmd.write_text(_build_windows_updater_script(staged, current_exe), encoding="utf-8")
        subprocess.Popen(
            ["cmd.exe", "/c", _win_plain_path(updater_cmd)],
            cwd=_win_plain_path(current_exe.parent),
            env=_clean_pyinstaller_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        return True, f"已验证新版 EXE（v{info.get('version', '?')}），正在重启更新"
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return False, f"远程更新失败：{exc}"


def _ack(client: httpx.Client, cmd_id: str, ok: bool, message: str) -> None:
    with contextlib.suppress(httpx.HTTPError):
        client.post(f"/internal/command/{cmd_id}/ack", json={"ok": ok, "message": message[:240]}, timeout=10)


def _try_auto_reenroll(client: httpx.Client, args) -> str | None:
    if not getattr(args, "auto_enroll", False):
        return None
    node_name = getattr(args, "node_name", "") or ""
    try:
        r = client.post("/windows/enroll", json={"name": node_name}, headers={}, timeout=10)
        if r.status_code != 200:
            return None
        data = r.json()
        token = str(data.get("token", "")).strip()
        if not token.startswith("rf_"):
            return None
        args.key_file.write_text(token + "\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(args.key_file, 0o600)
        print(f"密钥已自动重新注册为 {data.get('name', node_name)}，继续重连。", flush=True)
        return token
    except (httpx.HTTPError, OSError, ValueError):
        return None


def main():
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")
    _configure_windows_runtime()
    parser = argparse.ArgumentParser(description="启动渲染节点，每张物理卡使用一个独立节点密钥")
    parser.add_argument("--url", required=True)
    parser.add_argument("--key-file", required=True, type=Path)
    parser.add_argument("--gpu", choices=DEVICES, default=None)
    parser.add_argument("--device", type=int, default=0, help="宿主机 GPU 索引")
    parser.add_argument("--native", action="store_true", help="直接调用本机 Blender/FFmpeg 渲染（免 Docker）")
    parser.add_argument("--blender", type=Path, help="手动指定 Blender 可执行文件路径")
    parser.add_argument("--blender-only", action="store_true", help="仅接入 Blender 渲染任务")
    parser.add_argument("--label", default="", help="管理端显示的节点名称（默认自动识别主机名与显卡型号）")
    parser.add_argument("--work-dir", type=Path, help="本机临时渲染工作目录（自动清理残留）")
    parser.add_argument("--log-dir", type=Path, help="本机日志目录（自动清理过期日志）")
    parser.add_argument("--auto-enroll", action="store_true", help="同网段密钥失效时自动重新注册")
    parser.add_argument("--node-name", default="", help="自动注册使用的节点代号")
    parser.add_argument("--allow-lan-http", action="store_true", help="仅限已加密或可信局域网内使用 HTTP")
    parser.add_argument("--ca-file", type=Path, help="用于验证调度机证书的内部 CA 文件")
    parser.add_argument("--demo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform == "win32" and not args.demo:
        args.native = True
    if args.gpu is None:
        args.gpu = LOCAL_GPU if args.native else parser.error("请指定 --gpu 参数")
    u = urlsplit(args.url)
    if not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in {"", "/"}:
        parser.error("请指定不含路径和认证信息的服务根地址")
    if args.demo:
        if args.gpu != "CPU" or u.hostname != "127.0.0.1" or u.scheme != "http":
            parser.error("本机试跑仅接受 127.0.0.1 和 CPU")
    elif u.scheme != "https" and not (args.allow_lan_http and u.scheme == "http"):
        parser.error("节点默认要求 HTTPS，在可信局域网内连接时请加 --allow-lan-http")
    if not args.demo and not args.native and hasattr(os, "getuid") and os.getuid() == 0:
        parser.error("请使用非 root 专用用户运行 Docker 节点")
    if args.device < 0:
        parser.error("设备索引应不小于 0")
    if sys.platform != "win32" and (args.key_file.stat().st_mode & 0o077):
        parser.error("请将节点密钥文件权限设为 600")
    token = args.key_file.read_text(encoding="utf-8").strip()
    if not token:
        parser.error("节点密钥文件为空")

    work_root = (
        args.work_dir.expanduser().resolve()
        if args.work_dir
        else (Path.home() / "render-node" / ".work" if _is_native(args) else Path(tempfile.gettempdir()))
    )
    if _is_native(args):
        work_root.mkdir(parents=True, exist_ok=True)
        removed, freed = cleanup_local_storage(work_root, args.log_dir)
        if removed:
            print(f"启动自动清理本地残留：{removed} 项，释放 {freed / (1024 * 1024):.1f} MB", flush=True)

    env = _worker_env(args)
    if args.native:
        with contextlib.suppress(RuntimeError):
            os.environ.update({k: v for k, v in env.items() if k == "BLENDER_BIN"})
            print("Blender:", _binary("blender"), flush=True)
    probe_kinds = ("blender",) if args.blender_only else KINDS
    kinds = []
    probe_kwargs = {"creationflags": _no_window_flag()} if sys.platform == "win32" else {}
    for kind in probe_kinds:
        try:
            probe = subprocess.run(
                command(args, kind),
                timeout=120,
                stdin=subprocess.DEVNULL,
                check=False,
                env=env,
                **probe_kwargs,
            )
            if probe.returncode == 0:
                kinds.append(kind)
        except (OSError, subprocess.TimeoutExpired):
            print(f"{kind} 预检失败", file=sys.stderr)
    if not kinds:
        raise SystemExit("节点未上线。请检查 Blender、NVIDIA 驱动、卡型或本机软件。")

    label = _detect_label(args)
    platform_tag = _platform_tag()
    blender_ver = _detect_blender_version(env) if "blender" in kinds else ""
    started_at = time.monotonic()
    last_cleanup = time.time()
    paused = False
    status_note = "已上线，等待主控派单"
    print(f"就绪 · {label} · {args.gpu} · {', '.join(kinds)} -> {args.url}", flush=True)

    with httpx.Client(
        base_url=args.url,
        headers={"Authorization": "Bearer " + token},
        timeout=60,
        trust_env=False,
        verify=ssl.create_default_context(cafile=args.ca_file),
    ) as client:
        delay = 2
        reenroll_tried = False
        while True:
            try:
                # Periodic idle local cleanup
                if _is_native(args) and time.time() - last_cleanup >= CLEANUP_INTERVAL:
                    removed, freed = cleanup_local_storage(work_root, args.log_dir, max_age_sec=600)
                    last_cleanup = time.time()
                    if removed:
                        status_note = f"定时清理 {removed} 项，释放 {freed / (1024 * 1024):.1f} MB"
                        print(status_note, flush=True)

                if args.demo and client.get("/healthz").raise_for_status().json().get("mode") != "demo":
                    raise SystemExit("本机试跑禁止连接团队队列")
                payload = {
                    "gpu": args.gpu,
                    "kinds": kinds,
                    "label": label,
                    "platform": platform_tag,
                    "blender": blender_ver,
                    "disk_free_gb": _disk_free_gb(work_root),
                    "version": WORKER_VERSION,
                    "uptime_sec": round(time.monotonic() - started_at, 1),
                    "last_cleanup": last_cleanup,
                    "paused": paused,
                    "status_note": status_note,
                }
                response = client.post("/internal/claim", json=payload)
                if response.status_code in {401, 403}:
                    if response.status_code == 401 and not reenroll_tried:
                        reenroll_tried = True
                        new_token = _try_auto_reenroll(client, args)
                        if new_token:
                            client.headers["Authorization"] = "Bearer " + new_token
                            delay = 2
                            continue
                    raise SystemExit("节点密钥无效、已撤销或不在允许的内网网段")
                job = response.raise_for_status().json()
                delay = 2
                reenroll_tried = False
                if isinstance(job, dict) and "command" in job:
                    cmd_obj = job["command"]
                    cmd_id, action = cmd_obj["id"], cmd_obj["action"]
                    print(f"收到主控指令：{action} ({cmd_id[:8]})", flush=True)
                    if action == "pause":
                        paused = True
                        status_note = "已暂停接单（等待主控恢复）"
                        _ack(client, cmd_id, True, status_note)
                    elif action == "resume":
                        paused = False
                        status_note = "已恢复接单"
                        _ack(client, cmd_id, True, status_note)
                    elif action == "cleanup":
                        removed, freed = cleanup_local_storage(work_root, args.log_dir, max_age_sec=0)
                        last_cleanup = time.time()
                        free_gb = _disk_free_gb(work_root)
                        status_note = (
                            f"已清理 {removed} 项，释放 {freed / (1024 * 1024):.1f} MB，磁盘剩余 {free_gb:.1f} GB"
                        )
                        print(status_note, flush=True)
                        _ack(client, cmd_id, True, status_note)
                    elif action == "restart":
                        _ack(client, cmd_id, True, "正在重启节点…")
                        raise SystemExit(RESTART_EXIT_CODE)
                    elif action == "update":
                        ok, msg = _perform_self_update(client, work_root)
                        status_note = msg
                        _ack(client, cmd_id, ok, msg)
                        if ok:
                            raise SystemExit(UPDATE_EXIT_CODE)
                    elif action == "stop":
                        _ack(client, cmd_id, True, "已按主控指令停止节点")
                        raise SystemExit(STOP_EXIT_CODE)
                    else:
                        _ack(client, cmd_id, False, f"未知指令：{action}")
                    continue
                if job:
                    ok = process(client, args, job, work_root=work_root if _is_native(args) else None)
                    status_note = (
                        f"最近完成任务 {job['id'][:8]}" if ok else f"任务 {job['id'][:8]} 渲染异常（已上报）"
                    )
                    continue
            except (httpx.HTTPError, ValueError, OSError) as exc:
                print(f"调度器连接异常（{type(exc).__name__}），{delay}s 后自动重连…", file=sys.stderr, flush=True)
                delay = min(30, delay * 2)
            time.sleep(delay)


if __name__ == "__main__":

    def stop(*_):
        raise KeyboardInterrupt

    if hasattr(signal, "SIGTERM"):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except KeyboardInterrupt:
        pass
