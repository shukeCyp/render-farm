"""Foreground supervisor launched by the private desktop window."""

import fcntl
import json
import os
import sys

from . import lifetime
from .__main__ import STATE, cmd, stop_process, supervise
from .hub import job_node, validate_network
from .mine import slots, spool
from .store import Queue


def main():
    host, port = os.environ["FARM_LAN"], int(os.environ["API_PORT"])
    validate_network(host, port)
    q = Queue(STATE / "desktop")
    with (q.path / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with q.db() as db:
            db.execute("DELETE FROM nodes")
        env = dict(
            os.environ,
            FARM_MODE="mine",
            FARM_HOME=str(STATE),
            FARM_DESKTOP="1",
            FARM_STATE=str(q.path),
            API_HOST="127.0.0.1",
        )
        bindings = json.loads(env.pop("FARM_BINDINGS"))
        services = {"内网接口": cmd("farm.hub")}

        def register(rows):
            additions = {}
            for row in rows:
                alias, session, gpu = row["alias"], row["session"], row["gpu"]
                spool(STATE, alias)
                slot = gpu + ":" + session
                slots([slot])
                node = job_node(alias, session)
                if node in services or node in additions:
                    raise ValueError("该会话已经接入。")
                additions[node] = cmd("farm.mine", alias, slot)
            services.update(additions)

        children = {}

        def unregister(rows):
            nodes = [job_node(r["alias"], r["session"]) for r in rows]
            # Serialize with Queue.claim so that a checked idle worker cannot take another job.
            with q.db() as db:
                for node in nodes:
                    if (
                        node not in services
                        or db.execute(
                            "SELECT 1 FROM jobs WHERE status='running' AND worker=?", (node,)
                        ).fetchone()
                    ):
                        return False
                for node in nodes:
                    if node in children:
                        stop_process(children.pop(node))
                    services.pop(node)
                    db.execute("DELETE FROM nodes WHERE name=?", (node,))
            return True

        register(bindings)
        with lifetime.session(q.path, host, port, bindings, register, unregister) as stop:
            supervise(services, env, f"http://127.0.0.1:{port}", False, stop, children=children)


if __name__ == "__main__":
    if sys.stdin.isatty():
        raise SystemExit("请从个人管理端启动")
    main()
