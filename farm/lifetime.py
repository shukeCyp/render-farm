"""Small local supervisor state for the LAN render coordinator."""

import contextlib
import fcntl
import json
import os
import secrets
import time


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
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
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
    """Serialize mutations across independently opened desktop windows."""
    with (folder / "control.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("其他管理窗口正在操作，请稍后再试。") from exc
        yield


@contextlib.contextmanager
def session(folder, host, port):
    nonce = secrets.token_hex(16)
    info = {
        "nonce": nonce,
        "host": host,
        "port": port,
    }
    write_private(folder / "runtime.json", info)

    def should_stop():
        with contextlib.suppress(OSError, ValueError):
            if json.loads((folder / "stop.json").read_text()) == nonce:
                return True
        return False

    try:
        yield should_stop
    finally:
        (folder / "runtime.json").unlink(missing_ok=True)
        (folder / "stop.json").unlink(missing_ok=True)
