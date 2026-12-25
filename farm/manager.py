"""Local pywebview bridge. None of these methods are registered as HTTP routes."""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from functools import wraps
from pathlib import Path

import httpx

from . import desktop_accounts, fleet, gpu_modes, lifetime
from .__main__ import ROOT, STATE, cmd, stop_process
from .cm import CMError, _executable
from .diagnostics import OperationError, diagnose
from .hub import PROBE, detect, job_node, lan_message, validate_network
from .mine import slots, spool
from .operations import Operations
from .store import Queue

UI = ROOT / "farm" / "desktop"
SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def aliases():
    # Only local registry names, never the per-account credentials or CLI sessions.
    home = Path(os.getenv("COLAB_MANAGER_HOME", Path.home() / ".config" / "colab-manager")).expanduser()
    try:
        entries = json.loads((home / "accounts.json").read_text())["accounts"]
        if not isinstance(entries, dict):
            return []
    except (OSError, KeyError, TypeError, ValueError):
        return []
    names = []
    for alias in entries:
        try:
            spool(STATE, alias)
        except ValueError:
            continue
        names.append(alias)
    return sorted(names)


def _empty(alias):
    return {"alias": alias, "ok": None, "balance": None, "rate": None, "eligible": [], "sessions": []}


def _run(argv, timeout=90):
    try:
        p = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=timeout,
            text=True,
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise diagnose("timed out") from exc
    if p.returncode:
        fallback = "Blender 准备失败" if "farm.prepare" in argv else f"命令退出码 {p.returncode}"
        raise diagnose(p.stderr or p.stdout, fallback)
    return p.stdout


def _cm(*args, timeout=90):
    return _run([_executable(), *args], timeout)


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
        exclusive = method.__name__ in {"account_action", "add_account", "login", "shutdown"}
        if exclusive and not self._action.acquire(False):
            return {"ok": False, "message": "请等当前操作结束。"}
        try:
            msg = method(self, *args, **kwargs)
            self._log(msg)
            return {"ok": True, "message": msg}
        except (ValueError, CMError) as err:
            msg = str(err)
        except (
            OSError,
            TypeError,
            KeyError,
            RuntimeError,
            httpx.HTTPError,
            subprocess.SubprocessError,
        ) as err:
            msg = f"操作未完成（{type(err).__name__}），请检查本机配置和连接。"
        finally:
            if exclusive:
                self._action.release()
        self._log(msg)
        return {"ok": False, "message": msg}

    return action


class Desktop:
    def __init__(self, home=STATE):
        self._home = home
        self._q = Queue(home / "desktop")
        self._action = threading.Lock()
        self._closing = threading.Event()
        self._lock = threading.RLock()
        self._progress = {}
        self._ops = Operations(self._q.path)
        self._refreshing = threading.Lock()
        self._gpu_file = self._q.path / "gpu-choices.json"
        self._gpu_choices = list(gpu_modes.TYPES)
        with contextlib.suppress(OSError, ValueError):
            saved = json.loads(self._gpu_file.read_text())
            self._gpu_choices = list(gpu_modes.choices({"mode": "all_gpu", "gpu_choices": saved}))
        self._hidden = desktop_accounts.hidden(self._q.path)
        self._accounts = {a: _empty(a) for a in aliases() if a not in self._hidden}
        self._bindings = []
        self._messages = deque(maxlen=100)
        self._failures = self._q.path / "recent-failures.json"
        with contextlib.suppress(ValueError, TypeError, OSError):
            for line in json.loads(self._failures.read_text())[-30:]:
                if isinstance(line, str):
                    self._messages.append(line)
        self._proc = None
        self._host = detect()
        self._port = 8765
        self._url = ""
        self._log("已加载本机 cm 别名。刷新算力可查询实时余额与会话。")
        self._log("手动开机后自动准备 Blender 并进行 CUDA 试渲。")
        self._last_events = []
        self._seen_reports = set()
        self._resume()

    def _resume(self):
        info = lifetime.runtime(self._q.path)
        if not info:
            return False
        self._host, self._port = info["host"], info["port"]
        self._url = f"http://{self._host}:{self._port}"
        self._bindings = info["bindings"]
        for row in self._bindings:
            if row["alias"] in self._accounts:
                self._record(row["alias"], row["session"], row["gpu"])
        self._log("已连接后台，关闭窗口后接口仍会运行。")
        return True

    def _log(self, text):
        with self._lock:
            self._messages.append(time.strftime("%H:%M:%S") + "  " + str(text))

    def _remember_error(self, row, error):
        # Keep only classified errors from the local allowlist, never raw CLI responses.
        text = (
            time.strftime("%m-%d %H:%M:%S") + f"  {row['alias']} · {row['session']} · {row['gpu']}  {error}"
        )
        with self._lock, contextlib.suppress(OSError):
            recent = []
            with contextlib.suppress(ValueError, OSError):
                recent = json.loads(self._failures.read_text())
            if isinstance(recent, list):
                lifetime.write_private(self._failures, [*recent[-29:], text])

    def _running(self):
        info = lifetime.runtime(self._q.path)
        if info and (
            self._bindings != info["bindings"] or self._url != f"http://{info['host']}:{info['port']}"
        ):
            self._resume()
        return info is not None or (self._proc is not None and self._proc.poll() is None)

    def state(self):
        running = self._running()
        monitor = {}
        if running:
            try:
                monitor = json.loads((self._q.path / "monitor.json").read_text())
                events = monitor["events"]
                if events != self._last_events:
                    for message in events or ["会话状态已恢复。"]:
                        self._log(message)
                    self._last_events = events
            except (OSError, ValueError, KeyError):
                pass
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
                            f"Windows 接入失败（{host_tag} · {item.get('step', '')}）：{item.get('message', '')}"
                        )
        with self._lock:
            accounts = deepcopy(list(self._accounts.values()))
            jobs = self._ops.snapshot()
            owners = {(r["alias"], r["session"]) for r in jobs["operations"]}
            progress = [dict(v, active=k in owners) for k, v in self._progress.items()]
            bindings = self._bindings if running else []
            logs = list(self._messages)
        return {
            "accounts": accounts,
            "gpu_choices": self._gpu_choices.copy(),
            "hidden": self._hidden,
            **jobs,
            "refreshing": self._refreshing.locked(),
            "instances": fleet.instances(self._q, accounts, bindings, progress, monitor),
            "workers": self._q.workers(),
            "windows_reports": reports,
            "host": self._host,
            "port": self._port,
            "running": running,
            "busy": self._action.locked(),
            "bindings": self._bindings if running else [],
            "agent": lan_message(self._host, self._port) if running else "",
            "logs": logs,
            "url": self._url if running else "",
        }

    def save_gpu_choices(self, selected):
        try:
            choices = list(gpu_modes.choices({"mode": "all_gpu", "gpu_choices": selected}))
            with self._lock:
                lifetime.write_private(self._gpu_file, choices)
                self._gpu_choices = choices
            return {"ok": True}
        except (OSError, ValueError):
            return {"ok": False, "message": "未保存 GPU 偏好，本窗口的选择仍然有效。"}

    @_operation
    def refresh(self):
        if not self._refreshing.acquire(False):
            raise ValueError("正在刷新算力。")
        try:
            return self._refresh()
        finally:
            self._refreshing.release()

    def _refresh(self):
        started = time.time()
        self._hidden = desktop_accounts.hidden(self._q.path)
        names = [a for a in aliases() if a not in self._hidden]
        try:
            info = fleet.inventory(names, _cm)
        except (ValueError, OSError, CMError):
            with self._lock:
                for item in self._accounts.values():
                    item["ok"] = False
            raise ValueError("清单查询失败，请检查 cm 登录和网络。") from None
        rows = {}
        with self._lock:
            for name in names:
                row = info.get(name, _empty(name))
                if not row["ok"]:
                    row["ok"] = False
                    row["sessions"] = self._accounts.get(name, {}).get("sessions", [])
                rows[name] = row
            for alias, account in list(rows.items()):
                previous = self._accounts.get(alias)
                if previous and previous.get("checked", 0) > started:
                    rows[alias] = previous
            self._accounts = rows
            snapshot = self._ops.snapshot()
            active = {(r["alias"], r["session"]) for r in snapshot["operations"]}
            self._progress = {k: v for k, v in self._progress.items() if k in active or v["stamp"] >= started}
        self._prune_offline(info)
        return f"已刷新 {len(rows)} 个账号，{sum(bool(a['ok']) for a in rows.values())} 个查询成功。"

    def _prune_offline(self, inventory):
        """Detach only after the supervisor and a separate cloud read agree. Never stop a VM."""
        if self._closing.is_set() or not self._bindings:
            return
        folder = self._q.path

        def stale(row):
            alias, name = row["alias"], row["session"]
            account = inventory.get(alias)
            if not account or not account["ok"]:
                return False
            if any(s["name"] == name or not s["named"] for s in account["sessions"]):
                return False
            marker = folder / (job_node(alias, name) + ".offline")
            return marker.is_file() and marker.stat().st_mtime <= account["checked"]

        try:
            rows = [r for r in self._bindings if stale(r)]
            if not rows:
                return
            with self._ops.reserve(rows, "detach"), self._ops.mailbox:
                current = lifetime.runtime(folder)
                if not current or not current.get("can_detach") or self._closing.is_set():
                    return
                rows = [r for r in rows if r in current["bindings"] and stale(r)]
                if not rows:
                    return
                self._bindings = lifetime.detach_bindings(folder, current, rows)
            for row in rows:
                self._log(f"{row['alias']} · {row['session']} 已确认离线，移除本机派单绑定，腾出卡型名额。")
        except (ValueError, OSError):
            # A concurrent release or render owns the slot. Recheck on the next refresh.
            self._log("暂未移除离线绑定，下次刷新时重新核对。")

    @_operation
    def login(self, alias):
        if self._ops.snapshot()["active"]:
            raise ValueError("请等待实例操作结束后重新登录。")
        if alias not in aliases() or not self._accounts.get(alias, {}).get("reauth"):
            raise ValueError("请先刷新并选择登录失效的本机账号。")
        return self._authorize("auth", "login", alias)

    @_operation
    def add_account(self, alias):
        if not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}", alias):
            raise ValueError("别名应以字母或数字开头，限 1–32 位字母、数字、点、下划线或短横线。")
        spool(self._home, alias)
        if alias.casefold() in {a.casefold() for a in aliases()}:
            raise ValueError("该别名已存在，请使用其他别名或恢复已移出的账号。")
        return self._authorize("add", alias)

    def has_account(self, alias):
        return isinstance(alias, str) and alias in aliases()

    def _authorize(self, *args):
        # Keep the interactive OAuth flow and its output entirely outside the WebView.
        command = shlex.join([_executable(), *args, "--open"])
        if sys.platform == "darwin":
            script = """on run argv
                tell application "Terminal"
                    activate
                    do script (item 1 of argv)
                end tell
            end run"""
            try:
                _run(["/usr/bin/osascript", "-e", script, command], timeout=25)
            except (OSError, ValueError):
                _copy(command)
                return "终端未确认打开。已复制登录命令，请在本机终端执行。"
            return "请在终端完成登录，然后点刷新算力。"
        if sys.platform.startswith("linux"):
            shell_cmd = f"{command}; echo ''; echo '授权完成后按回车关闭窗口'; read _"
            candidates = (
                ("x-terminal-emulator", ["-e", "sh", "-c", shell_cmd]),
                ("gnome-terminal", ["--", "sh", "-c", shell_cmd]),
                ("konsole", ["-e", "sh", "-c", shell_cmd]),
                ("xfce4-terminal", ["-e", "sh -c " + shlex.quote(shell_cmd)]),
                ("alacritty", ["-e", "sh", "-c", shell_cmd]),
                ("kitty", ["sh", "-c", shell_cmd]),
                ("xterm", ["-e", "sh", "-c", shell_cmd]),
            )
            for term, term_args in candidates:
                exe = shutil.which(term)
                if exe:
                    try:
                        subprocess.Popen(
                            [exe, *term_args],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        return "已在系统终端打开登录，请完成后点刷新算力。"
                    except OSError:
                        continue
        with contextlib.suppress(ValueError, OSError, subprocess.SubprocessError):
            _copy(command)
            return "已复制登录命令，请在本机终端执行后点刷新算力。"
        return f"请在本机终端执行：{command}"

    @_operation
    def account_action(self, alias, action, confirmation=""):
        # An unrelated account's retry timer must not block deleting an idle login.
        with self._ops.account(alias):
            if self._running() and any(b["alias"] == alias for b in self._bindings):
                raise ValueError("请先释放该账号已接入的实例，再操作账号。")
            folder = self._q.path
            if action == "restore" and alias in desktop_accounts.hidden(folder):
                desktop_accounts.restore(folder, alias)
                if alias in aliases():
                    self._accounts[alias] = _empty(alias)
                self._hidden = desktop_accounts.hidden(folder)
                return f"已恢复显示 {alias}，请刷新算力。"
            if alias not in self._accounts or alias not in aliases():
                raise ValueError("找不到该账号，请刷新。")
            if action == "delete":
                desktop_accounts.remove(folder, alias, confirmation, _cm)
                message = f"已删除 {alias} 的本机 cm 登录。"
            elif action == "hide":
                desktop_accounts.hide(folder, alias)
                message = f"已移出 {alias}。云端会话不会自动停止。"
            else:
                raise ValueError("未知操作。")
            with self._lock:
                self._accounts.pop(alias, None)
                self._hidden = desktop_accounts.hidden(folder)
            return message

    def _record(self, alias, session, gpu):
        with self._lock:
            item = self._accounts[alias]
            item["sessions"] = [s for s in item["sessions"] if s["name"] != session] + [
                {"name": session, "gpu": gpu}
            ]

    def _mark(self, row, stage, allocated=False):
        with self._lock:
            self._progress[row["alias"], row["session"]] = dict(
                **row, stage=stage, allocated=allocated, stamp=time.time()
            )
        self._log(f"{row['alias']} · {row['session']} · {row['gpu']}  {stage}")

    def _validate(self, rows):
        if type(rows) is not list:
            raise ValueError("请重新选择实例。")
        gpu_modes.validate(rows)
        for row in rows:
            alias, session, gpu = row["alias"], row["session"], row["gpu"]
            if alias not in self._accounts or type(row["create"]) is not bool:
                raise ValueError("请选择本机已有的账号。")
            spool(self._home, alias)
            slots([gpu + ":" + session])
            if row["create"] and any(s["name"] == session for s in self._accounts[alias]["sessions"]):
                raise ValueError("存在同名会话，请选择接入已有实例。")

    def _allocate(self, row, nonce, plan=None):
        if self._closing.is_set() or (plan and plan.stopped(row)):
            raise ValueError("已跳过")
        if (lifetime.runtime(self._q.path) or {}).get("nonce") != nonce:
            raise ValueError("内网服务已变更，已停止申请。")
        alias, session, gpu = row["alias"], row["session"], row["gpu"]
        if row.get("mode") == "all_gpu" and gpu not in gpu_modes.choices(row):
            raise ValueError("已阻止申请未勾选的 GPU。")
        label = f"{alias} · {session} · {gpu}"
        self._mark(row, "申请中")
        try:
            _cm("@" + alias, "new", "-s", session, "--gpu", gpu, timeout=300)
        except OperationError as exc:
            # A timeout does not imply rejection. Reconcile before scheduling any retry.
            self._mark(row, "核对分配结果")
            try:
                account = fleet.inventory([alias], _cm).get(alias)
            except (ValueError, OSError, KeyError, RuntimeError, TypeError):
                account = None
            if not account or not account["ok"]:
                raise OperationError(exc.stage, f"{exc} 云端清单无法核实。", exc.retry_after) from exc
            self._prune_offline({alias: account})
            if not any(s["named"] and s["name"] == session and s["gpu"] == gpu for s in account["sessions"]):
                cards = "、".join(
                    f"{g} × {sum(s['gpu'] == g for s in account['sessions'])}" for g in gpu_modes.TYPES
                )
                failure = OperationError(
                    exc.stage, f"{exc} 本次申请 {gpu}，云端已有 {cards}，未查到同名实例。", exc.retry_after
                )
                failure.allocation_failed = True
                raise failure from exc
            self._log(label + " · 命令异常，但云端已确认分配。")

    def _attach(self, row, prepare):
        alias, session, gpu = row["alias"], row["session"], row["gpu"]
        label = f"{alias} · {session} · {gpu}"
        self._mark(row, "准备 Blender", True)
        if prepare:
            self._log("正在准备 Blender 5.2.4 与 CUDA 实渲验收 " + label)
            detail = _run(
                cmd("farm.prepare", "--account", alias, "--session", session, "--gpu", gpu, "--blender-only"),
                timeout=1900,
            )
            for line in detail.splitlines():
                if line.startswith(("Blender 5.2.4 ", "Blender Cycles CUDA ")):
                    self._log(label + " · " + line.split("。")[0][:60])
        self._log("已准备好 " + label)
        return {"alias": alias, "session": session, "gpu": gpu}

    @_operation
    def launch(self, rows, prepare, host, port):
        with self._ops.reserve(rows, "launch") as plan:
            if self._closing.is_set():
                raise ValueError("窗口已关闭，未发出申请。")
            return self._launch(rows, host, port, plan, prepare_blender=bool(prepare))

    def stop_retries(self, alias=None, session=None):
        self._ops.stop(alias, session)
        msg = "已停止全部后续申请。" if alias is None else "已跳过此台，继续下一台。"
        msg += "已发出的申请仍会核对结果。"
        self._log(msg)
        return {"ok": True, "message": msg}

    def _failure(self, row, exc, plan):
        allocated = self._progress[row["alias"], row["session"]]["allocated"]
        stage = "准备失败" if allocated else "申请未确认"
        if isinstance(exc, OperationError):
            stage = exc.stage
            self._remember_error(row, exc)
            if exc.stage in {"服务暂不可用", "分配被拒"}:
                self._log(f"{row['alias']} · {row['session']}  {exc}")
        previous = row["gpu"]
        if not allocated and plan.schedule(row, exc):
            if row["gpu"] != previous:
                self._log(f"{row['alias']} · {row['session']}  {previous} 申请失败，下次尝试 {row['gpu']}。")
            self._mark(row, stage + " · 等待重试")
            return
        if not allocated and row["create"] and plan.pause(row, stage):
            self._mark(row, stage + " · 等待跳过")
            self._log(str(exc) if isinstance(exc, ValueError) else "请检查云端实例。")
            return
        if not allocated and plan.stopped(row):
            stage = "已停止重试"
        plan.finish(row)
        self._mark(row, stage, allocated)
        detail = str(exc) if isinstance(exc, ValueError) else "请检查 cm 登录和云端清单。"
        self._log(f"{row['alias']} · {row['session']}  {detail} 请刷新核对，已开的实例可能计费。")

    def _ensure_server(self, rows, host, port):
        attaching = self._running()
        self._validate(rows)
        if rows and set(desktop_accounts.hidden(self._q.path)).intersection(r["alias"] for r in rows):
            raise ValueError("账号已移出，请刷新。")
        if attaching:
            current = lifetime.runtime(self._q.path)
            if not rows or (host, port) != (self._host, self._port):
                raise ValueError("请使用当前服务地址，选择要追加的实例。")
            if not current or not current.get("multi"):
                raise ValueError("旧版服务请先重启内网接口再开机。")
            gpu_modes.validate(current["bindings"] + rows)
        else:
            self._start_server(host, port)
            if not rows:
                return "内网接口已启动。"
            current = lifetime.runtime(self._q.path)
        if not current:
            raise ValueError("本地服务未就绪。")
        return current

    def _bind(self, nonce, prepared):
        # This mailbox is shared by every batch. Never append to a stale binding list.
        with self._ops.mailbox:
            current = lifetime.runtime(self._q.path)
            if not current or current.get("nonce") != nonce:
                raise ValueError("后台已变化，请核对云端实例。")
            lifetime.validate_bindings(current["bindings"] + [prepared])
            self._bindings = lifetime.append_bindings(self._q.path, current, [prepared])

    def _launch(self, rows, host, port, plan, prepare_blender=True):
        with self._ops.mailbox:
            current = self._ensure_server(rows, host, port)
            if not rows:
                return current
        groups = plan.begin(rows)
        for row in rows:
            self._mark(row, "核对中" if row in groups[row["alias"]] else "账号排队中")
        count = 0
        # Only the coordinator advances each account's FIFO. A retry retains its head
        # across the entire backoff. Preparation never occupies the allocation lane.
        with (
            ThreadPoolExecutor(max_workers=4) as checks,
            ThreadPoolExecutor(max_workers=6) as allocations,
            ThreadPoolExecutor(max_workers=6) as workers,
        ):
            pending, requests, tasks = {}, {}, {}
            acquired = set()

            def check_rows(alias, items, retry):
                for row in items:
                    self._mark(row, "重试前核对" if retry else "核对中")
                options = {"retry": True} if retry else {}
                if any(gpu_modes.flexible(r) for r in items):
                    options["reserved"] = {
                        (r["session"], r["gpu"]) for r in self._bindings if r["alias"] == alias
                    }
                    options["reserved"].update((n, g) for a, n, g in acquired if a == alias)
                future = checks.submit(fleet.preflight, alias, items, _cm, **options)
                pending[future] = (items, retry)

            def advance(row):
                if not row["create"]:
                    return
                next_row, cancelled = plan.advance(row)
                for cancelled_row in cancelled:
                    self._mark(cancelled_row, "已取消排队")
                    self._ops.finish(plan, cancelled_row)
                if next_row:
                    check_rows(next_row["alias"], [next_row], False)

            def fail(row, exc):
                self._failure(row, exc, plan)
                if not plan.pending(row):
                    advance(row)
                    self._ops.finish(plan, row)

            def prepare(row):
                self._record(row["alias"], row["session"], row["gpu"])
                if self._closing.is_set():
                    self._mark(row, "待接入", True)
                    advance(row)
                    self._ops.finish(plan, row)
                    return
                acquired.add((row["alias"], row["session"], row["gpu"]))
                self._mark(row, "等待准备 Blender" if prepare_blender else "准备接入", True)
                advance(row)
                tasks[workers.submit(self._attach, row, prepare_blender)] = row

            for alias, items in groups.items():
                check_rows(alias, items, False)
            while True:
                ready, stopped, delay = plan.take()
                for row in stopped:
                    self._mark(row, "已停止重试")
                    advance(row)
                    self._ops.finish(plan, row)
                for alias, items in ready.items():
                    check_rows(alias, items, True)
                if not pending and not tasks and not requests:
                    if delay is None:
                        break
                    plan.wake.wait(delay)
                    continue
                completed, _ = wait(
                    [*pending, *requests, *tasks],
                    timeout=min(0.3, delay) if delay is not None else None,
                    return_when=FIRST_COMPLETED,
                )
                for task in completed:
                    if task in pending:
                        items, retry = pending.pop(task)
                        try:
                            acct, denied = task.result()
                            live = {s["name"]: s["gpu"] for s in acct["sessions"] if s.get("named", True)}
                            with self._lock:
                                if not retry and items == groups.get(acct["alias"]):
                                    # Inventory may overlap a concurrent release or preparation.
                                    prior = self._accounts[acct["alias"]]
                                    if prior.get("checked", 0) <= acct.get("checked", 0):
                                        self._accounts[acct["alias"]] = acct
                        except (OSError, TypeError, KeyError, RuntimeError, ValueError) as exc:
                            for row in items:
                                fail(row, exc)
                            continue
                        for row in items:
                            name = row["session"]
                            if row["create"] and plan.stopped(row):
                                self._mark(row, "已停止重试")
                                advance(row)
                                self._ops.finish(plan, row)
                            elif name in denied:
                                fail(row, ValueError(denied[name]))
                            elif not row["create"] or (retry and live.get(name) == row["gpu"]):
                                prepare(row)
                            else:
                                requests[
                                    allocations.submit(self._allocate, row, current.get("nonce"), plan)
                                ] = row
                        continue
                    allocating = task in requests
                    row = (requests if allocating else tasks).pop(task)
                    try:
                        prepared = task.result()
                        if allocating:
                            prepare(row)
                            continue
                        self._bind(current.get("nonce"), prepared)
                        acquired.discard((row["alias"], row["session"], row["gpu"]))
                        self._mark(row, "已接入", True)
                        self._ops.finish(plan, row)
                        count += 1
                    except (
                        ValueError,
                        RuntimeError,
                        OSError,
                        KeyError,
                        TypeError,
                        subprocess.SubprocessError,
                    ) as exc:
                        if allocating:
                            fail(row, exc)
                        else:
                            self._failure(row, exc, plan)
                            self._ops.finish(plan, row)
        msg = f"本批成功接入 {count} 台，{len(rows) - count} 台未接入。"
        if not count:
            raise ValueError(msg + "请查看运行日志。")
        return msg

    def _start_server(self, host, port):
        validate_network(host, port)
        self._host, self._port = host, port
        self._url = f"http://{host}:{port}"
        bindings = []
        env = dict(
            os.environ,
            FARM_HOME=str(self._home),
            API_PORT=str(port),
            FARM_LAN=host,
            FARM_BINDINGS=json.dumps(bindings),
        )
        self._bindings = bindings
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
        raise ValueError("本地服务启动失败，请检查地址、端口与是否重复启动。已申请的云实例请单独核对。")

    def _client(self):
        return httpx.Client(
            base_url=self._url,
            trust_env=False,
            timeout=3,
        )

    def _halt(self):
        if self._proc is None or self._proc.poll() is not None:
            lifetime.request_shutdown(self._q.path)
        else:
            stop_process(self._proc)
            self._proc = None

    @_operation
    def shutdown(self):
        with lifetime.control(self._q.path):
            self._halt()
            self._progress.clear()
        return "本地服务已停止，已开云实例仍可能消耗算力。"

    @_operation
    def release(self, alias, session):
        return self._release_many([{"alias": alias, "session": session}])

    @_operation
    def release_many(self, rows):
        return self._release_many(rows)

    def _release_many(self, rows):
        if not isinstance(rows, list) or not rows:
            raise ValueError("请选择要释放的实例。")
        with self._ops.reserve(rows, "release"):
            state = self.state()
            known = {(r["alias"], r["session"]): r for r in state["instances"] if r["named"]}
            groups, selected = {}, set()
            for r in rows:
                alias, name = key = (r["alias"], r["session"])
                item = known.get(key)
                if not item or key in selected or not SESSION.fullmatch(name) or item["stage"] == "渲染中":
                    raise ValueError("实例重复、未知或正在渲染，请刷新后重新选择。")
                if r.get("gpu", item["gpu"]) != item["gpu"] or alias not in self._accounts:
                    raise ValueError("实例信息已变化，请刷新后重新选择。")
                selected.add(key)
                groups.setdefault(alias, []).append(
                    {"alias": alias, "session": name, "gpu": item["gpu"], "create": False}
                )
            for alias, targets in groups.items():
                _, denied = fleet.preflight(alias, targets, _cm)
                if denied:
                    name, reason = next(iter(denied.items()))
                    raise ValueError(f"{alias} · {name}  {reason} 本批未释放。")
            with self._ops.mailbox:
                current = lifetime.runtime(self._q.path)
                if current:
                    detach = [r for r in current["bindings"] if (r["alias"], r["session"]) in selected]
                    if detach:
                        self._bindings = lifetime.detach_bindings(self._q.path, current, detach)
            for r in rows:
                self._mark(
                    {
                        "alias": r["alias"],
                        "session": r["session"],
                        "gpu": known[r["alias"], r["session"]]["gpu"],
                    },
                    "释放中",
                )

            # cm stop mutates per-account session state. Run one at a time within an account.
            def stop_group(alias):
                for row in groups[alias]:
                    name = row["session"]
                    try:
                        _cm("@" + alias, "stop", "-s", name)
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._log(
                            f"{alias} · {name}  {exc if isinstance(exc, ValueError) else '释放命令异常'}"
                        )

            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(stop_group, groups))
            try:
                fresh = fleet.inventory(list(groups), _cm)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                fresh = {}
            released = 0
            with self._lock:
                for alias, targets in groups.items():
                    acct = fresh.get(alias)
                    if acct and acct["ok"]:
                        self._accounts[alias] = acct
                    else:
                        self._accounts[alias]["ok"] = False
                    for row in targets:
                        name = row["session"]
                        self._progress.pop((alias, name), None)
                        if (
                            acct
                            and acct["ok"]
                            and not any(
                                s["name"] == name or (not s["named"] and s["gpu"] == row["gpu"])
                                for s in acct["sessions"]
                            )
                        ):
                            released += 1
                            self._log(f"{alias} · {name}  已释放")
                        else:
                            self._log(f"{alias} · {name}  未确认释放，请刷新核对，可能仍计费。")
            msg = f"已确认释放 {released} 台。"
            if released < len(selected):
                raise ValueError(msg + f"另有 {len(selected) - released} 台未确认，请刷新核对。")
            return msg

    def _worker_payload(self, name, token, rotated=False):
        base = self._url or f"http://{self._host}:{self._port}"
        return {
            "ok": True,
            "message": f"已{'轮换' if rotated else '创建'}渲染节点 {name}，请保存密钥并在 Windows 电脑接入。",
            "name": name,
            "token": token,
            "url": base,
            "setup_url": f"{base}/windows",
            "ps_command": f"$env:FARM_KEY='{token}'; irm '{base}/windows/install.ps1' | iex",
            "command": f"启动渲染节点.bat --url {base} --key {token}",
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
            return f"内网传输自检通过。已接入 {len(pool['nodes'])} 个会话，未提交 GPU 任务。"

    def _open(self, path):
        self._require()
        webbrowser.open(self._url + path)
        return "已打开接口文档。" if path == "/docs" else "已打开渲染控制台。"

    @_operation
    def open_console(self):
        return self._open("/")

    @_operation
    def open_docs(self):
        return self._open("/docs")

    def _can_close(self):
        # Cocoa calls this synchronously. Never wait for a CLI command or a batch.
        self._close()
        return True

    def _close(self):
        self._closing.set()
        self._ops.stop(None, None)  # Wake all timers. The LAN supervisor is independent.


def _guard_webview_callbacks(window, closing):
    # pywebview's Cocoa bridge sends a JS completion from a non-daemon thread
    # and waits forever if WKWebView is torn down between dispatch and reply.
    # Only these fire-and-forget replies may be discarded at window teardown.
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
    html = (UI / "index.html").read_text()
    html = html.replace(
        '<link rel="stylesheet" href="./admin.css">', "<style>" + (UI / "admin.css").read_text() + "</style>"
    )
    html = html.replace('<script defer src="./admin.js"></script>', "")
    html = html.replace("</body>", "<script>" + (UI / "admin.js").read_text() + "</script></body>")
    window = webview.create_window(
        "我的渲染农场",
        html=html,
        js_api=bridge,
        width=1120,
        height=780,
        min_size=(900, 655),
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
