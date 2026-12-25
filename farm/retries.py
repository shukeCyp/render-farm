"""Per-batch allocation retries. Waiting does not occupy a worker or retry Blender."""

import threading
import time
from collections import deque

from . import gpu_modes
from .diagnostics import OperationError

INTERVAL = 10
TRANSIENT = {"分配被拒", "服务暂不可用", "连接超时", "网络异常", "请求受限", "清单暂不可用"}


def key(row):
    return row["alias"], row["session"]


class AllocationRetries:
    def __init__(self):
        self.lock = threading.Lock()
        self.entries = {}
        self.lanes = {}
        self.cancelled = set()
        self.stop_all = False
        self.wake = threading.Event()

    def reset(self):
        with self.lock:
            self.entries.clear()
            self.lanes.clear()
            self.cancelled.clear()
            self.stop_all = False
            self.wake.clear()

    def begin(self, rows):
        initial = {}
        with self.lock:
            for row in rows:
                alias = row["alias"]
                group = initial.setdefault(alias, [])
                if row["create"]:
                    lane = self.lanes.setdefault(alias, deque())
                    lane.append(row)
                    if len(lane) > 1:
                        continue
                group.append(row)
        return initial

    def queues(self):
        with self.lock:
            return [
                {
                    "alias": alias,
                    "session": row["session"],
                    "position": i,
                    "mode": row.get("mode", "fixed"),
                    "gpu_choices": list(row.get("gpu_choices", [])),
                }
                for alias, lane in self.lanes.items()
                for i, row in enumerate(lane, 1)
            ]

    def advance(self, row):
        with self.lock:
            lane = self.lanes[row["alias"]]
            if lane[0] != row:
                raise RuntimeError("账号队列顺序异常")
            lane.popleft()
            self.entries.pop(key(row), None)
            if self.stop_all or not lane:
                return None, list(self.lanes.pop(row["alias"]))
            return lane[0], []

    def pending(self, row):
        with self.lock:
            return key(row) in self.entries

    def pause(self, row, reason):
        with self.lock:
            if len(self.lanes.get(row["alias"], ())) < 2 or self.stop_all or key(row) in self.cancelled:
                return False
            self.entries[key(row)] = {"row": row, "due": None, "number": 0, "reason": reason, "paused": True}
            return True

    def stop(self, alias=None, session=None):
        with self.lock:
            if alias is None:
                self.stop_all = True
            elif (alias, session) in self.entries or (
                alias in self.lanes and self.lanes[alias][0]["session"] == session
            ):
                self.cancelled.add((alias, session))
            self.wake.set()

    def stopped(self, row):
        with self.lock:
            return self.stop_all or key(row) in self.cancelled

    def schedule(self, row, error):
        if not row["create"] or not isinstance(error, OperationError):
            return False
        try_next = (
            row.get("mode") == "all_gpu"
            and error.stage == "卡型被拒"
            and getattr(error, "allocation_failed", False)
        )
        if error.stage not in TRANSIENT and not try_next:
            return False
        with self.lock:
            k = key(row)
            if self.stop_all or k in self.cancelled:
                return False
            delay = max(INTERVAL, error.retry_after or (60 if error.stage == "请求受限" else 0))
            prior = self.entries.get(k, {})
            failures = prior.get("failures", 0)
            if try_next or (
                gpu_modes.flexible(row)
                and getattr(error, "allocation_failed", False)
                and error.stage in {"分配被拒", "服务暂不可用", "连接超时", "网络异常"}
            ):
                failures += 1
                row["gpu"] = gpu_modes.after_failure(row, failures)
            self.entries[k] = {
                "failures": failures,
                "row": row,
                "reason": str(error).split(" · ")[0] if str(error).startswith("HTTP ") else error.stage,
                "detail": str(error),
                "number": prior.get("number", 0) + 1,
                "due": time.monotonic() + delay,
            }
            return True

    def finish(self, row):
        with self.lock:
            self.entries.pop(key(row), None)

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            return [
                {
                    "alias": a,
                    "session": s,
                    "reason": v["reason"],
                    "detail": v.get("detail", ""),
                    "number": v["number"],
                    "paused": v.get("paused", False),
                    "remaining": max(0, v["due"] - now) if v["due"] is not None else None,
                }
                for (a, s), v in self.entries.items()
                if not self.stop_all and (a, s) not in self.cancelled
            ]

    def take(self):
        """Drain due timers. A pending check or running allocation keeps its cancellation handle."""
        ready, stopped, delays = {}, [], []
        with self.lock:
            now = time.monotonic()
            for k, item in list(self.entries.items()):
                if item["due"] is None and not item.get("paused"):
                    continue
                if self.stop_all or k in self.cancelled:
                    stopped.append(self.entries.pop(k)["row"])
                elif item.get("paused"):
                    delays.append(60)
                elif item["due"] <= now:
                    ready.setdefault(k[0], []).append(item["row"])
                    item["due"] = None
                else:
                    delays.append(item["due"] - now)
            self.wake.clear()
        return ready, stopped, min(delays, default=None)
