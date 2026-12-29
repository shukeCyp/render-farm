"""Local pywebview desktop controller for managing LAN Windows NVIDIA render nodes."""

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from functools import wraps
from pathlib import Path

import httpx

from . import lifetime
from .__main__ import ROOT, STATE, cmd, stop_process
from .api import APP_VERSION, _exe_sha256, _find_windows_exe
from .hub import PROBE, detect, lan_message, validate_network
from .store import WORKER_ACTIONS, Queue

UI = ROOT / "farm" / "desktop"
GITHUB_EXE_URL = "https://github.com/shukeCyp/render-farm/releases/latest/download/render-node.exe"
ACTION_LABELS = {
    "pause": "暂停接单",
    "resume": "恢复接单",
    "cleanup": "清理本地目录",
    "restart": "重启节点",
    "update": "远程更新 EXE",
    "stop": "停止节点",
}


def _copy(text):
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/pbcopy"],
            input=text.encode(),
            check=True,
            env={**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"},
        )
        return
    if sys.platform.startswith("linux"):
        for argv in (
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ):
            exe = shutil.which(argv[0])
            if exe:
                subprocess.run([exe, *argv[1:]], input=text.encode(), check=True, timeout=5)
                return
        raise ValueError("未找到剪贴板工具（wl-copy / xclip / xsel），请直接从页面选中复制。")
    if sys.platform == "win32":
        subprocess.run(["clip"], input=text.encode("utf-16le"), check=True, timeout=5)
        return
    raise ValueError("当前系统不支持自动复制剪贴板，请直接从页面选中复制。")


def _operation(method):
    @wraps(method)
    def action(self, *args, **kwargs):
        if self._closing.is_set():
            return {"ok": False, "message": "管理窗口正在关闭。"}
        exclusive = method.__name__ in {"start_lan", "shutdown", "fetch_windows_exe"}
        if exclusive and not self._action.acquire(False):
            return {"ok": False, "message": "请等当前操作结束。"}
        try:
            msg = method(self, *args, **kwargs)
            self._log(msg)
            return {"ok": True, "message": msg}
        except ValueError as err:
            msg = str(err)
        except (OSError, TypeError, KeyError, RuntimeError, httpx.HTTPError, subprocess.SubprocessError) as err:
            msg = f"操作未完成（{type(err).__name__}），请检查本机配置和连接。"
        finally:
            if exclusive:
                self._action.release()
        self._log(msg)
        return {"ok": False, "message": msg}

    return action


class Desktop:
    def __init__(self, home=STATE):
        self._home = Path(home)
        self._q = Queue(self._home / "desktop")
        self._action = threading.Lock()
        self._closing = threading.Event()
        self._lock = threading.RLock()
        self._messages = deque(maxlen=200)
        self._seen_reports = set()
        self._proc = None
        self._host = detect()
        self._port = 8765
        self._url = ""
        self._log("局域网 Blender 渲染集群主控已就绪。")
        self._log("子电脑只需运行 render-node.exe 即可自动上线，并由本机统一远程控制。")
        self._resume()

    def _resume(self):
        info = lifetime.runtime(self._q.path)
        if not info:
            return False
        self._host, self._port = info["host"], info["port"]
        self._url = f"http://{self._host}:{self._port}"
        self._log(f"已连接后台内网服务 {self._url}，关闭窗口后接口与节点托管继续运行。")
        return True

    def _log(self, text):
        with self._lock:
            self._messages.append(time.strftime("%H:%M:%S") + "  " + str(text))

    def _running(self):
        info = lifetime.runtime(self._q.path)
        if info and self._url != f"http://{info['host']}:{info['port']}":
            self._resume()
        return info is not None or (self._proc is not None and self._proc.poll() is None)

    def _exe_status(self):
        exe = _find_windows_exe(self._q.path)
        if not exe:
            return {"available": False, "size": 0, "sha256": "", "version": APP_VERSION}
        return {
            "available": True,
            "size": exe.stat().st_size,
            "sha256": _exe_sha256(exe),
            "version": APP_VERSION,
        }

    def state(self):
        running = self._running()
        reports = []
        with contextlib.suppress(OSError, ValueError):
            raw_reports = json.loads((self._q.path / "windows-reports.json").read_text(encoding="utf-8"))
            if isinstance(raw_reports, list):
                reports = list(reversed(raw_reports))
                for item in raw_reports:
                    rid = item.get("id")
                    if rid and rid not in self._seen_reports:
                        self._seen_reports.add(rid)
                        host_tag = item.get("hostname") or item.get("peer") or "Windows"
                        self._log(
                            f"节点上报异常（{host_tag} · {item.get('step', '')}）：{item.get('message', '')}"
                        )
        with self._lock:
            logs = list(self._messages)
        base = self._url if running else f"http://{self._host}:{self._port}"
        return {
            "workers": self._q.workers(),
            "jobs": self._q.jobs(100),
            "stats": self._q.stats(),
            "windows_reports": reports,
            "exe": self._exe_status(),
            "host": self._host,
            "port": self._port,
            "running": running,
            "busy": self._action.locked(),
            "agent": lan_message(self._host, self._port) if running else "",
            "setup_url": base + "/windows" if self._host else "",
            "logs": logs,
            "url": self._url if running else "",
            "version": APP_VERSION,
        }

    def _start_server(self, host, port):
        validate_network(host, port)
        self._host, self._port = host, port
        self._url = f"http://{host}:{port}"
        env = dict(
            os.environ,
            FARM_HOME=str(self._home),
            API_PORT=str(port),
            FARM_LAN=host,
        )
        self._proc = subprocess.Popen(
            cmd("farm.host"),
            cwd=ROOT,
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with self._client() as c:
                for _ in range(60):
                    if not self._running() or self._closing.is_set():
                        break
                    try:
                        if c.get("/healthz").raise_for_status().json().get("lan") is True:
                            return
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.2)
        except Exception:
            self._halt()
            raise
        self._halt()
        raise ValueError("本地服务启动失败，请检查地址、端口与是否重复启动。")

    def _client(self):
        return httpx.Client(base_url=self._url, trust_env=False, timeout=5)

    def _halt(self):
        if self._proc is None or self._proc.poll() is not None:
            lifetime.request_shutdown(self._q.path)
        else:
            stop_process(self._proc)
            self._proc = None

    @_operation
    def start_lan(self, host="", port=8765):
        if self._running():
            return f"内网接口已在运行：{self._url}"
        target_host = str(host or self._host).strip()
        target_port = int(port or self._port)
        with lifetime.control(self._q.path):
            self._start_server(target_host, target_port)
        return f"内网接口已启动：{self._url}（子电脑下载页：{self._url}/windows）"

    @_operation
    def shutdown(self):
        with lifetime.control(self._q.path):
            self._halt()
        return "内网服务已停止。子电脑节点会自动保持等待，待本机重启后自动重连。"

    def _worker_payload(self, name, token, rotated=False):
        base = self._url or f"http://{self._host}:{self._port}"
        return {
            "ok": True,
            "message": f"已{'轮换' if rotated else '创建'}渲染节点 {name}。",
            "name": name,
            "token": token,
            "url": base,
            "setup_url": f"{base}/windows",
            "command": f"render-node.exe --url {base} --key {token}",
        }

    def add_worker(self, name):
        if self._closing.is_set():
            return {"ok": False, "message": "管理窗口正在关闭。"}
        try:
            clean = str(name or "").strip()
            token = self._q.key(clean, "worker")
            self._log(f"已创建渲染节点凭证：{clean}")
            return self._worker_payload(clean, token, rotated=False)
        except (ValueError, OSError) as err:
            return {"ok": False, "message": str(err)}

    def rotate_worker(self, name):
        if self._closing.is_set():
            return {"ok": False, "message": "管理窗口正在关闭。"}
        try:
            clean = str(name or "").strip()
            token = self._q.key(clean, "worker", rotate=True)
            self._log(f"已轮换渲染节点凭证：{clean}")
            return self._worker_payload(clean, token, rotated=True)
        except (ValueError, OSError) as err:
            return {"ok": False, "message": str(err)}

    @_operation
    def remove_worker(self, name):
        clean = str(name or "").strip()
        self._q.revoke(clean, role="worker")
        return f"已移除渲染节点 {clean}。"

    @_operation
    def control_worker(self, name, action):
        clean = str(name or "").strip()
        act = str(action or "").strip()
        if act not in WORKER_ACTIONS:
            raise ValueError(f"不支持的远程指令：{act}")
        if act == "update" and not self._exe_status()["available"]:
            raise ValueError("主控机尚未缓存 render-node.exe，请先点击「拉取最新 EXE」。")
        self._q.enqueue_command(clean, act)
        return f"已向节点 {clean} 下发指令：{ACTION_LABELS[act]}。"

    @_operation
    def control_all_workers(self, action):
        act = str(action or "").strip()
        if act not in WORKER_ACTIONS:
            raise ValueError(f"不支持的远程指令：{act}")
        if act == "update" and not self._exe_status()["available"]:
            raise ValueError("主控机尚未缓存 render-node.exe，请先点击「拉取最新 EXE」。")
        workers = [w for w in self._q.workers() if w["online"]]
        if not workers:
            raise ValueError("当前没有在线的渲染节点。")
        for w in workers:
            self._q.enqueue_command(w["name"], act)
        return f"已向全部 {len(workers)} 台在线节点下发指令：{ACTION_LABELS[act]}。"

    @_operation
    def fetch_windows_exe(self, url=GITHUB_EXE_URL):
        """Download the latest render-node.exe from GitHub Releases into local state for LAN distribution."""
        target = self._q.path / "render-node.exe"
        staged = self._q.path / "render-node.exe.part"
        is_local = url.startswith(("http://127.0.0.1", "http://localhost"))
        proxy = None
        if not is_local:
            for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                val = os.environ.get(var, "").strip()
                if val.startswith(("http://", "https://")):
                    proxy = val
                    break
        try:
            with (
                httpx.Client(follow_redirects=True, timeout=180, trust_env=False, proxy=proxy) as client,
                client.stream("GET", url) as r,
            ):
                r.raise_for_status()
                first = True
                size = 0
                with staged.open("wb") as f:
                    for chunk in r.iter_bytes(1024 * 1024):
                        if first:
                            if not chunk.startswith(b"MZ"):
                                raise ValueError("下载的文件不是有效的 Windows 可执行文件。")
                            first = False
                        f.write(chunk)
                        size += len(chunk)
            if size < 1024:
                raise ValueError("下载的 render-node.exe 文件大小异常。")
            os.replace(staged, target)
            return f"已缓存最新 render-node.exe（{size / (1024 * 1024):.1f} MB），子电脑现可从内网直接下载与远程更新。"
        finally:
            staged.unlink(missing_ok=True)

    @_operation
    def clear_reports(self):
        path = self._q.path / "windows-reports.json"
        lifetime.write_private(path, [])
        self._seen_reports.clear()
        return "已清空节点异常反馈记录。"

    @_operation
    def cancel_job(self, job_id):
        clean = str(job_id or "").strip()
        job = self._q.cancel_admin(clean)
        return f"已取消任务「{job['name']}」（{clean[:8]}）。"

    @_operation
    def stop_partial_job(self, job_id):
        clean = str(job_id or "").strip()
        job = self._q.request_stop_partial_admin(clean)
        return f"已通知节点提前收尾「{job['name']}」（{clean[:8]}），当前帧完成后将打包返回已渲帧。"

    @_operation
    def retry_job(self, job_id):
        clean = str(job_id or "").strip()
        job = self._q.retry_admin(clean)
        return f"已重新入队任务「{job['name']}」（{clean[:8]}），等待主控分配空闲节点。"

    @_operation
    def purge_jobs(self, scope="failed"):
        count, freed = self._q.purge_jobs(scope)
        if not count:
            return "没有可清理的历史任务或残留文件。"
        label = "全部已完成/失败历史任务" if scope == "all_done" else "失败与已取消任务"
        return f"已清理 {count} 项{label}，释放主控存储 {freed / (1024 * 1024):.1f} MB。"

    @_operation
    def set_storage_policy(self, auto_cleanup=True, threshold_gib=32.0):
        policy = self._q.save_storage_policy(auto_cleanup=bool(auto_cleanup), threshold_gib=float(threshold_gib))
        removed, freed = self._q.auto_cleanup_if_needed(force_recent=True) if policy["auto_cleanup"] else (0, 0)
        extra = f"（已立即自动清理 {removed} 项，释放 {freed / (1024 * 1024):.1f} MB）" if removed else ""
        if policy["auto_cleanup"]:
            return f"已启用主控自动清理：超过 {policy['threshold_gib']:g} GB 时自动清理旧任务{extra}。"
        return "已关闭主控按阈值自动清理（队列达到总上限时仍会保护性淘汰旧任务）。"

    @_operation
    def submit_sample(self):
        """Submit the built-in sample scene directly from the master console to verify GPU rendering."""
        sample = ROOT / "试跑素材" / "样片.blend"
        if not sample.is_file():
            raise ValueError("未找到内置试跑样片文件。")
        online = [w for w in self._q.workers() if w["online"] and not w["paused"]]
        if not online:
            raise ValueError("当前没有在线且未暂停的渲染节点，请先确认子电脑已上线。")
        staged = self._q.files / (f"sample-{int(time.time() * 1000)}.part")
        try:
            shutil.copy2(sample, staged)
            job = self._q.submit(
                "local",
                "主控试渲-样片.blend",
                "blender",
                "auto",
                {"frame": 1, "frame_end": 1, "samples": 4, "engine": "cycles"},
                staged,
            )
            return f"已下发试渲任务「{job['name']}」（{job['id'][:8]}），主控将自动分配给空闲 GPU 节点。"
        finally:
            staged.unlink(missing_ok=True)

    @_operation
    def copy_text(self, text, label="内容"):
        if not isinstance(text, str) or not text:
            raise ValueError("没有可复制的内容。")
        _copy(text)
        return f"已复制{label}。"

    def _require(self):
        if not self._running():
            raise ValueError("请先启动内网服务。")

    @_operation
    def copy_agent(self):
        self._require()
        _copy(lan_message(self._host, self._port))
        return "已复制，直接粘贴给同一内网电脑上的 Agent。"

    @_operation
    def test(self):
        self._require()
        with self._client() as c:
            pool = c.get("/v1/pool").raise_for_status().json()
            res = (
                c.post("/v1/check", content=PROBE, headers={"Content-Type": "application/octet-stream"})
                .raise_for_status()
                .json()
            )
            if res.get("sha256") != hashlib.sha256(PROBE).hexdigest() or res.get("bytes") != len(PROBE):
                raise ValueError("传输校验失败。")
            return f"内网传输自检通过。当前在线 {len(pool['nodes'])} 台渲染节点。"

    def _open(self, path):
        self._require()
        webbrowser.open(self._url + path)
        if path == "/docs":
            return "已打开接口文档。"
        if path == "/windows":
            return "已打开 Windows 节点下载页。"
        return "已打开渲染控制台。"

    @_operation
    def open_console(self):
        return self._open("/")

    @_operation
    def open_docs(self):
        return self._open("/docs")

    @_operation
    def open_windows_page(self):
        return self._open("/windows")

    def _can_close(self):
        self._close()
        return True

    def _close(self):
        self._closing.set()


def _guard_webview_callbacks(window, closing):
    evaluate = window.evaluate_js

    def evaluate_while_open(script, *args, **kwargs):
        if closing.is_set():
            return None
        if script.startswith("window.pywebview._returnValuesCallbacks["):
            threading.Thread(target=evaluate, args=(script, *args), kwargs=kwargs, daemon=True).start()
            return None
        return evaluate(script, *args, **kwargs)

    window.evaluate_js = evaluate_while_open


def main(bridge=None):
    import webview

    os.umask(0o077)
    if bridge is None:
        bridge = Desktop()
    webview.settings["ALLOW_FILE_URLS"] = False
    html = (UI / "index.html").read_text(encoding="utf-8")
    html = html.replace(
        '<link rel="stylesheet" href="./admin.css">',
        "<style>" + (UI / "admin.css").read_text(encoding="utf-8") + "</style>",
    )
    html = html.replace('<script defer src="./admin.js"></script>', "")
    html = html.replace("</body>", "<script>" + (UI / "admin.js").read_text(encoding="utf-8") + "</script></body>")
    window = webview.create_window(
        "局域网 Blender 渲染集群 · 主控台",
        html=html,
        js_api=bridge,
        width=1160,
        height=780,
        min_size=(920, 655),
        text_select=True,
        background_color="#0c0d10",
    )
    if sys.platform == "darwin":
        _guard_webview_callbacks(window, bridge._closing)
    window.events.closing += bridge._can_close
    window.events.closed += bridge._close
    try:
        webview.start(private_mode=True, debug=False)
    except Exception as exc:
        if sys.platform.startswith("linux"):
            print(
                "无法打开 Linux 桌面窗口，请先安装 WebKitGTK 依赖：\n"
                "  Ubuntu/Debian: sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-webkit2-4.1\n"
                "  Arch Linux:    sudo pacman -S python-gobject webkit2gtk-4.1\n"
                f"详细错误：{exc}",
                file=sys.stderr,
            )
            raise SystemExit(1) from None
        raise
    finally:
        bridge._close()


if __name__ == "__main__":
    main()
