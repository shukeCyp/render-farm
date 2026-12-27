"""Foreground supervisor launched by the local desktop manager."""

import fcntl
import os
import sys

from . import lifetime
from .__main__ import STATE, cmd, supervise
from .hub import validate_network
from .store import Queue


def main():
    host, port = os.environ["FARM_LAN"], int(os.environ["API_PORT"])
    validate_network(host, port)
    q = Queue(STATE / "desktop")
    with (q.path / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        env = dict(
            os.environ,
            FARM_MODE="mine",
            FARM_HOME=str(STATE),
            FARM_DESKTOP="1",
            FARM_STATE=str(q.path),
            API_HOST="127.0.0.1",
        )
        services = {"内网接口": cmd("farm.hub")}
        with lifetime.session(q.path, host, port) as stop:
            supervise(services, env, f"http://127.0.0.1:{port}", False, stop)


if __name__ == "__main__":
    if sys.stdin.isatty():
        raise SystemExit("请从桌面管理端启动")
    main()
