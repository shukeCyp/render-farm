"""An owner-only spool for explicit tasks on existing named sessions.

Idle polling and job leases are purely local. There is no HTTP worker or account
API here. Only a new job calls the same command used for a personal file.
"""

import argparse
import contextlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from fastapi import HTTPException

from .render import GPU_TYPES, KINDS, is_sequence
from .store import GIB, Queue, digest


def spool(home, alias):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}", alias) or alias.lower() in {
        "best",
        "auto",
        "default",
        "all",
    }:
        raise ValueError("个人队列需要本人的固定 cm 账号别名")
    return home / "mine" / digest(alias)[:24]


def slots(values):
    parsed = {}
    for value in values:
        gpu, _, session = value.partition(":")
        if gpu not in GPU_TYPES or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", session):
            raise ValueError("请使用 GPU:会话名，支持 L4、T4、G4、A100、H100")
        if session in parsed:
            raise ValueError("同一会话只能绑定一次")
        parsed[session] = gpu
    return parsed


def transfer(q, account, session, gpu, job, *, node=None):
    node = node or session
    ident, lease = job["id"], job["lease"]
    with q.db() as db:
        row = q.leased(db, node, ident, lease)
        suffix = Path(row["name"]).suffix.lower()
        if row["owner"] != "local" or row["attempts"] != 1:
            raise ValueError("上次执行中断。为避免重复消耗，请检查会话再手动提交")
    with tempfile.TemporaryDirectory(dir=q.path) as tmp:
        source = Path(tmp) / ("input" + suffix)
        out_ext = "mp4" if job["kind"] == "ffmpeg" else ("zip" if is_sequence(job["options"]) else "png")
        result = Path(tmp) / f"out.{out_ext}"
        os.link(q.files / (ident + ".src"), source)
        argv = [
            sys.executable,
            "-P",
            "-m",
            "farm.personal",
            "--account",
            account,
            "--session",
            session,
            "--gpu",
            gpu,
        ]
        for key, value in job["options"].items():
            flag = key.replace("_", "-")
            if type(value) is bool:
                argv += ["--" + ("" if value else "no-") + flag]
            elif key == "camera":
                argv += ["--camera=" + value]
            else:
                argv += ["--" + flag, str(value)]
        print(f"个人会话 {session} · {gpu} · {ident}", flush=True)
        proc = subprocess.Popen([*argv, source, result], stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            end = time.monotonic() + 7200
            while proc.poll() is None:
                if time.monotonic() > end:
                    raise ValueError("本地等待超时，请检查远端会话和消耗")
                try:
                    proc.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    q.renew(node, ident, lease)
            if proc.returncode or not result.is_file():
                engine = job["options"].get("engine", "cycles")
                if engine != "cycles":
                    raise ValueError(f"{engine} 渲染失败，检查远端图形后端和场景相机，未改用其他引擎")
                raise ValueError("Colab 执行失败，请核对 GPU 会话、CUDA、资源打包及相机设置")
            if result.stat().st_size > 2 * GIB:
                raise ValueError("产物超过 2 GiB，请分段处理")
            q.finish(node, ident, lease, part=result)
        finally:
            if proc.poll() is None:
                print("本地已停止等待，远端任务可能仍在执行，请检查对应会话。", flush=True)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("account")
    p.add_argument("slot")
    a = p.parse_args()
    session, gpu = next(iter(slots([a.slot]).items()))
    home = Path(os.environ["FARM_HOME"])
    directory = spool(home, a.account)
    node = session
    if os.environ.get("FARM_DESKTOP") == "1":
        from .hub import job_node

        node = job_node(a.account, session)
        directory = home / "desktop"

    if (
        os.environ.get("FARM_MODE") != "mine"
        or os.environ.get("API_HOST") != "127.0.0.1"
        or directory != Path(os.environ["FARM_STATE"])
    ):
        raise SystemExit("仅供个人本机队列使用")
    q = Queue(directory)
    while True:
        desktop = os.environ.get("FARM_DESKTOP") == "1"
        if desktop and (q.path / (node + ".offline")).exists():
            with q.db() as db:
                db.execute("DELETE FROM nodes WHERE name=?", (node,))
            time.sleep(5)
            continue
        job = q.claim(node, gpu, ["blender"] if desktop else KINDS)
        if not job:
            time.sleep(2)
            continue
        try:
            transfer(q, a.account, session, gpu, job, node=node)
        except (ValueError, OSError, HTTPException) as exc:
            with contextlib.suppress(HTTPException):
                message = str(exc) if isinstance(exc, ValueError) else "个人任务中断，请检查磁盘和远端会话"
                q.finish(node, job["id"], job["lease"], error=message)


if __name__ == "__main__":

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except KeyboardInterrupt:
        pass
