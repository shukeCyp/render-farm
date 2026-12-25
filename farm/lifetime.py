"""Small local supervisor state. Control files never reach the web surface."""

import contextlib
import fcntl
import json
import os
import secrets
import threading
import time

from .hub import job_node
from .render import GPU_TYPES

MAX_SLOTS = 5


def validate_bindings(rows):
    names, counts = set(), {}
    for row in rows:
        a, name, gpu = row["alias"], row["session"], row["gpu"]
        if gpu not in GPU_TYPES or (a, name) in names:
            raise ValueError("会话名重复或卡型无效，请核对实例列表。")
        names.add((a, name))
        counts[a] = counts.get(a, 0) + 1
        if counts[a] > MAX_SLOTS:
            raise ValueError(f"{a} 最多接入 {MAX_SLOTS} 台 GPU 实例。")


def runtime(folder):
    try:
        with (folder / "service.lock").open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return json.loads((folder / "runtime.json").read_text())
    except (OSError, ValueError):
        return None
    return None


def write_private(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.chmod(0o600)
    os.replace(tmp, path)


def request_shutdown(folder):
    current = runtime(folder)
    if not current:
        return
    write_private(folder / "stop.json", current["nonce"])
    for _ in range(150):
        time.sleep(0.15)
        if not runtime(folder):
            return
    raise ValueError("正在等待服务停止，请稍后再次查看。")


@contextlib.contextmanager
def control(folder):
    """Serialize cloud operations across independently opened desktop windows."""
    with (folder / "control.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("其他管理窗口正在操作，请稍后再试。") from exc
        yield


def append_bindings(folder, current, rows):
    """Only the local supervisor with this nonce can accept these prepared sessions."""
    nonce = current["nonce"]
    request = folder / "attach.json"
    expected = current["bindings"] + rows
    write_private(request, {"nonce": nonce, "rows": rows})
    try:
        for _ in range(150):
            info = runtime(folder)
            if not info or info["nonce"] != nonce:
                break
            if info["bindings"] == expected:
                return expected
            time.sleep(0.15)
    finally:
        request.unlink(missing_ok=True)
    raise ValueError("未收到接入回执，请刷新并核对已申请的云端实例。")


def check_sessions(folder, rows):
    """Only read resource inventory. Never send activity to an idle Colab kernel."""
    from .manager import _cm

    if not rows:
        return
    aliases = sorted({r["alias"] for r in rows})
    try:
        data = json.loads(_cm("usage", *aliases, "--json", timeout=75))
        accounts = {r["alias"]: r for r in data["accounts"] if r["ok"]}
    except Exception:  # noqa: BLE001 - monitoring failures must not stop active renders
        accounts = {}
    events, states = [], []
    for row in rows:
        alias, session = row["alias"], row["session"]
        acct = accounts.get(alias)
        path = folder / (job_node(alias, session) + ".offline")
        states.append({**row, "state": "unknown"})
        if not acct or len(acct.get("assignments", [])) < acct.get("assignments_count", 0):
            events.append(f"{alias} 暂时无法确认会话状态")
            continue
        alive = any(
            item.get("session_name") == session and item.get("accelerator") == row["gpu"]
            for item in acct["assignments"]
        )
        if alive:
            states[-1]["state"] = "online"
            path.unlink(missing_ok=True)
        elif any(
            not i.get("session_name") and i.get("accelerator") == row["gpu"] for i in acct["assignments"]
        ):
            events.append(f"{alias} · {session} 暂时无法核实会话名")
        else:
            states[-1]["state"] = "offline"
            path.touch()
            events.append(f"{alias} · {session} 未找到，已暂停派单。请刷新算力并重新接入。")
    write_private(folder / "monitor.json", {"stamp": time.time(), "events": events, "sessions": states})


@contextlib.contextmanager
def session(folder, host, port, bindings, register, unregister=None):
    validate_bindings(bindings)
    nonce = secrets.token_hex(16)
    info = {
        "nonce": nonce,
        "host": host,
        "port": port,
        "bindings": bindings,
        "can_append": True,
        "multi": True,
        "can_detach": unregister is not None,
    }
    for row in bindings:
        (folder / (job_node(row["alias"], row["session"]) + ".offline")).unlink(missing_ok=True)
    write_private(folder / "runtime.json", info)
    write_private(folder / "monitor.json", {"stamp": time.time(), "events": []})
    done = threading.Event()

    def poll():
        while not done.wait(180):
            with contextlib.suppress(OSError):
                check_sessions(folder, bindings.copy())

    threading.Thread(target=poll, daemon=True).start()

    def should_stop():
        with contextlib.suppress(OSError, ValueError):
            if json.loads((folder / "stop.json").read_text()) == nonce:
                return True
        # This runs on the supervisor thread between passes over its children.
        request = folder / "attach.json"
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            command = json.loads(request.read_text())
            request.unlink()
            if command["nonce"] == nonce:
                rows = command["rows"]
                if type(rows) is not list or not rows:
                    return False
                if command.get("remove"):
                    if not unregister or any(row not in bindings for row in rows):
                        return False
                    if unregister(rows):
                        bindings[:] = [r for r in bindings if r not in rows]
                        write_private(folder / "runtime.json", info)
                    else:
                        write_private(folder / "refused.json", command["remove"])
                    return False
                validate_bindings(bindings + rows)
                for row in rows:
                    (folder / (job_node(row["alias"], row["session"]) + ".offline")).unlink(missing_ok=True)
                register(rows)
                bindings.extend(rows)
                write_private(folder / "runtime.json", info)
        return False

    try:
        yield should_stop
    finally:
        done.set()
        (folder / "runtime.json").unlink(missing_ok=True)
        (folder / "stop.json").unlink(missing_ok=True)


def detach_bindings(folder, current, rows):
    if not current.get("can_detach"):
        raise ValueError("请重启旧版内网服务后再释放已接入的实例。")
    request = folder / "attach.json"
    expected = [r for r in current["bindings"] if r not in rows]
    key = secrets.token_hex(16)
    refused = folder / "refused.json"
    write_private(request, {"nonce": current["nonce"], "rows": rows, "remove": key})
    try:
        for _ in range(150):
            info = runtime(folder)
            if not info or info["nonce"] != current["nonce"]:
                break
            if info["bindings"] == expected:
                return expected
            if refused.exists() and json.loads(refused.read_text()) == key:
                raise ValueError("所选实例有任务正在执行，已取消释放。")
            time.sleep(0.15)
    finally:
        request.unlink(missing_ok=True)
        refused.unlink(missing_ok=True)
    raise ValueError("未确认停止派单，未向云端发送释放请求。")
