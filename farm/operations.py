"""Coordinate independent desktop jobs without holding a UI-wide lock over network I/O."""

import contextlib
import threading

from . import lifetime
from .retries import AllocationRetries, key


class Operations:
    def __init__(self, folder):
        self.folder = folder
        self.mailbox = threading.Lock()
        self.lock = threading.RLock()
        self.guard = contextlib.ExitStack()
        self.jobs = {}
        self.owners = {}
        self.editing = set()

    @contextlib.contextmanager
    def account(self, alias):
        if not isinstance(alias, str):
            raise ValueError("账号别名无效。")  # noqa: TRY004
        with self.lock:
            if alias in self.editing or any(a == alias for a, _ in self.owners):
                raise ValueError("该账号有进行中的操作，请稍后再试。")
            self.editing.add(alias)
        try:
            with self.reserve([], "account"):
                yield
        finally:
            with self.lock:
                self.editing.discard(alias)

    @contextlib.contextmanager
    def reserve(self, rows, kind):
        if not isinstance(rows, list):
            raise TypeError("请选择实例。")
        keys = {key(row) for row in rows}
        if len(keys) != len(rows):
            raise ValueError("实例重复，请刷新。")
        job = AllocationRetries()
        creates = {r["alias"] for r in rows if kind == "launch" and r["create"]}
        with self.lock:
            if any(a in self.editing for a, _ in keys):
                raise ValueError("该账号正在修改，请稍后再试。")
            if keys.intersection(self.owners):
                raise ValueError("选中的实例正在处理，请选择其他实例。")
            if any(creates.intersection(other) for other in self.jobs.values()):
                raise ValueError("该账号已有申请队列，请等待或跳过队首。其他实例仍可接入或释放。")
            if not self.jobs:
                # Other windows may not mutate this supervisor until our last job exits.
                self.guard.enter_context(lifetime.control(self.folder))
            self.jobs[job] = creates
            for k in keys:
                self.owners[k] = (job, kind)
        try:
            yield job
        finally:
            with self.lock:
                self.jobs.pop(job)
                for k in keys:
                    if self.owners.get(k, (None,))[0] is job:
                        self.owners.pop(k)
                if not self.jobs:
                    self.guard.close()

    def finish(self, job, row):
        with self.lock:
            k = key(row)
            if self.owners.get(k, (None,))[0] is job:
                del self.owners[k]

    def snapshot(self):
        with self.lock:
            return {
                "active": bool(self.jobs),
                "creating": sorted({alias for creates in self.jobs.values() for alias in creates}),
                "queues": [r for job in self.jobs for r in job.queues()],
                "retries": [r for job in self.jobs for r in job.snapshot()],
                "operations": [
                    {"alias": k[0], "session": k[1], "kind": kind} for k, (_, kind) in self.owners.items()
                ],
            }

    def stop(self, alias, session):
        with self.lock:
            for job in self.jobs:
                job.stop(alias, session)
