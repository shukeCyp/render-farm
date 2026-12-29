"""One coordinator process. All claims, commands, and terminal transitions take an SQLite write lock."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException

GIB = 1024**3
MAX_INPUT_BYTES = 32 * GIB
MAX_OUTPUT_BYTES = 32 * GIB
LEASE = 90
MAX_TRIES = 3
MAX_ACTIVE = 5
MAX_STORAGE = max(4, int(os.getenv("FARM_MAX_STORAGE_GIB", "128"))) * GIB
RETENTION = 72 * 3600
EVICT_GRACE = 600  # Keep freshly finished results at least 10 minutes before LRU eviction.
MAX_LOG_CHARS = 131072
WORKER_ACTIONS = ("pause", "resume", "cleanup", "restart", "update", "stop")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def show(row, *, include_worker=False, include_log=False):
    fields = (
        "id",
        "kind",
        "name",
        "gpu",
        "assigned_gpu",
        "status",
        "created_at",
        "updated_at",
        "attempts",
        "error",
        "input_bytes",
        "result_bytes",
    )
    keys = row.keys()
    started_at = float(row["started_at"] or 0.0) if "started_at" in keys else 0.0
    finished_at = float(row["finished_at"] or 0.0) if "finished_at" in keys else 0.0
    now = time.time()
    status = row["status"]
    if status == "running":
        base_start = started_at or float(row["updated_at"])
        duration_sec = max(0.0, round(now - base_start, 1))
    elif status in ("succeeded", "failed", "cancelled"):
        if started_at > 0:
            duration_sec = max(0.0, round((finished_at or float(row["updated_at"])) - started_at, 1))
        elif status in ("succeeded", "failed"):
            duration_sec = max(0.0, round(float(row["updated_at"]) - float(row["created_at"]), 1))
        else:
            duration_sec = 0.0
    else:
        duration_sec = 0.0
    if started_at > 0:
        wait_sec = max(0.0, round(started_at - float(row["created_at"]), 1))
    elif status == "queued":
        wait_sec = max(0.0, round(now - float(row["created_at"]), 1))
    else:
        wait_sec = 0.0
    data = {
        **{k: row[k] for k in fields},
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_sec": duration_sec,
        "wait_sec": wait_sec,
        "options": json.loads(row["options"]),
        "has_log": bool(row["log"]) if "log" in keys else False,
        "stop_partial": bool(row["stop_partial"]) if "stop_partial" in keys else False,
        "note": (row["note"] or "") if "note" in keys else "",
    }
    if include_worker:
        data["worker"] = (row["worker"] or "") if "worker" in keys else ""
    if include_log:
        data["log"] = (row["log"] or "") if "log" in keys else ""
    return data


class Queue:
    def __init__(self, directory: Path):
        self.path = directory.resolve()
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.files = self.path / "files"
        self.files.mkdir(mode=0o700, exist_ok=True)
        self._policy_file = self.path / "storage-policy.json"
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS keys(
              name TEXT PRIMARY KEY, role TEXT NOT NULL, hash TEXT UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
              gpu TEXT NOT NULL, options TEXT NOT NULL, status TEXT NOT NULL,
              created_at REAL NOT NULL, updated_at REAL NOT NULL,
              input_bytes INTEGER NOT NULL, result_bytes INTEGER DEFAULT 0,
              assigned_gpu TEXT, worker TEXT, lease TEXT, expires REAL,
              attempts INTEGER DEFAULT 0, error TEXT, log TEXT DEFAULT '',
              stop_partial INTEGER DEFAULT 0, note TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS by_status ON jobs(status, created_at);
            CREATE INDEX IF NOT EXISTS by_member ON jobs(owner, created_at);
            CREATE TABLE IF NOT EXISTS nodes(
              name TEXT PRIMARY KEY, gpu TEXT, kinds TEXT, last_seen REAL,
              label TEXT DEFAULT '', platform TEXT DEFAULT '',
              ip TEXT DEFAULT '', paused INTEGER DEFAULT 0,
              blender TEXT DEFAULT '', disk_free_gb REAL DEFAULT 0,
              version TEXT DEFAULT '', uptime_sec REAL DEFAULT 0,
              last_cleanup REAL DEFAULT 0, status_note TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS commands(
              id TEXT PRIMARY KEY, worker TEXT NOT NULL, action TEXT NOT NULL,
              created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
              result TEXT DEFAULT '');
            CREATE INDEX IF NOT EXISTS by_worker_cmd ON commands(worker, status, created_at);
            """)
            cols = {r["name"] for r in db.execute("PRAGMA table_info(nodes)")}
            migrations = (
                ("label", "TEXT DEFAULT ''"),
                ("platform", "TEXT DEFAULT ''"),
                ("ip", "TEXT DEFAULT ''"),
                ("paused", "INTEGER DEFAULT 0"),
                ("blender", "TEXT DEFAULT ''"),
                ("disk_free_gb", "REAL DEFAULT 0"),
                ("version", "TEXT DEFAULT ''"),
                ("uptime_sec", "REAL DEFAULT 0"),
                ("last_cleanup", "REAL DEFAULT 0"),
                ("status_note", "TEXT DEFAULT ''"),
            )
            for col, ddl in migrations:
                if col not in cols:
                    db.execute(f"ALTER TABLE nodes ADD COLUMN {col} {ddl}")
            job_cols = {r["name"] for r in db.execute("PRAGMA table_info(jobs)")}
            for col, ddl in (
                ("started_at", "REAL DEFAULT 0"),
                ("finished_at", "REAL DEFAULT 0"),
                ("log", "TEXT DEFAULT ''"),
                ("stop_partial", "INTEGER DEFAULT 0"),
                ("note", "TEXT DEFAULT ''"),
            ):
                if col not in job_cols:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path / "queue.sqlite3", timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def key(self, name, role, rotate=False, out=None):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name) or role not in {"member", "worker"}:
            raise ValueError("名称限 1–48 个英文、数字、下划线或短横线。")
        token = "rf_" + secrets.token_urlsafe(32)
        with self.db() as db:
            old = db.execute("SELECT role,hash FROM keys WHERE name=?", (name,)).fetchone()
            reusable_worker = (
                old and role == "worker" and old["role"] == "worker" and old["hash"] == "revoked-" + name
            )
            if old and not reusable_worker and (not rotate or old["role"] != role):
                raise ValueError("名称已使用。相同身份换密钥请加 --rotate，其他身份请使用新名称。")
            db.execute("INSERT OR REPLACE INTO keys VALUES(?,?,?)", (name, role, digest(token)))
            if out is not None:
                # Keep the previous credential active if writing a rotated key fails.
                with out.open("x", encoding="utf-8") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(token + "\n")
                    f.flush()
                    os.fsync(f.fileno())
        return token

    def revoke(self, name, *, role=None):
        with self.db() as db:
            if role is not None:
                row = db.execute("SELECT role FROM keys WHERE name=?", (name,)).fetchone()
                if not row or row["role"] != role:
                    raise ValueError("未找到此节点名称。" if role == "worker" else "未找到此名称。")
            if not db.execute("UPDATE keys SET hash='revoked-'||name WHERE name=?", (name,)).rowcount:
                raise ValueError("未找到此名称。")
            db.execute("DELETE FROM nodes WHERE name=?", (name,))
            db.execute("DELETE FROM commands WHERE worker=?", (name,))
            db.execute(
                """UPDATE jobs SET status='cancelled',updated_at=?,lease=NULL,expires=NULL
                          WHERE owner=? AND status IN ('queued','running')""",
                (time.time(), name),
            )

    def auth(self, token, role):
        with self.db() as db:
            row = db.execute("SELECT name,role FROM keys WHERE hash=?", (digest(token),)).fetchone()
        if not row:
            raise HTTPException(401, "密钥无效或已撤销", headers={"WWW-Authenticate": "Bearer"})
        if row["role"] != role:
            raise HTTPException(403, "密钥角色不符")
        return row["name"]

    @staticmethod
    def reclaim(db, now):
        db.execute(
            """UPDATE jobs SET
            status=CASE WHEN attempts>=? THEN 'failed' ELSE 'queued' END,
            error=CASE WHEN attempts>=? THEN '节点多次失联，请检查后重新提交' ELSE NULL END,
            started_at=CASE WHEN attempts>=? THEN started_at ELSE 0 END,
            finished_at=CASE WHEN attempts>=? THEN ? ELSE 0 END,
            stop_partial=0,note='',
            assigned_gpu=NULL,worker=NULL,lease=NULL,expires=NULL,updated_at=?
            WHERE status='running' AND expires<=?""",
            (MAX_TRIES, MAX_TRIES, MAX_TRIES, MAX_TRIES, now, now, now),
        )

    def storage_policy(self):
        default_threshold = min(64.0, MAX_STORAGE / GIB * 0.75)
        policy = {
            "auto_cleanup": True,
            "threshold_gib": round(default_threshold, 1) if default_threshold >= 1.0 else default_threshold,
            "last_cleanup": 0.0,
            "last_removed": 0,
            "last_freed_bytes": 0,
        }
        try:
            raw = json.loads(self._policy_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("auto_cleanup"), bool):
                    policy["auto_cleanup"] = raw["auto_cleanup"]
                if isinstance(raw.get("threshold_gib"), (int, float)) and raw["threshold_gib"] > 0:
                    policy["threshold_gib"] = float(raw["threshold_gib"])
                for k in ("last_cleanup", "last_removed", "last_freed_bytes"):
                    if isinstance(raw.get(k), (int, float)):
                        policy[k] = raw[k]
        except (OSError, ValueError):
            pass
        return policy

    def save_storage_policy(self, *, auto_cleanup=None, threshold_gib=None, last_cleanup=None, last_removed=None, last_freed_bytes=None):
        policy = self.storage_policy()
        if auto_cleanup is not None:
            policy["auto_cleanup"] = bool(auto_cleanup)
        if threshold_gib is not None:
            val = float(threshold_gib)
            max_gib = round(MAX_STORAGE / GIB, 1)
            if not (1.0 <= val <= max_gib):
                raise ValueError(f"自动清理阈值必须在 1–{max_gib:g} GB 之间。")
            policy["threshold_gib"] = round(val, 1)
        if last_cleanup is not None:
            policy["last_cleanup"] = float(last_cleanup)
        if last_removed is not None:
            policy["last_removed"] = int(last_removed)
        if last_freed_bytes is not None:
            policy["last_freed_bytes"] = int(last_freed_bytes)
        tmp = self._policy_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(policy, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, self._policy_file)
        return policy

    def _evict_to_target(self, db, target_bytes: int, *, respect_grace: bool = True) -> tuple[int, int]:
        used = db.execute("SELECT COALESCE(SUM(input_bytes+result_bytes),0) FROM jobs").fetchone()[0]
        if used <= target_bytes:
            return 0, 0
        cutoff = time.time() - EVICT_GRACE if respect_grace else time.time() + 1
        evicted_ids = []
        freed = 0
        for query, params in (
            (
                """SELECT id, input_bytes + result_bytes AS total FROM jobs
                WHERE status IN ('failed','cancelled') ORDER BY updated_at ASC""",
                (),
            ),
            (
                """SELECT id, input_bytes + result_bytes AS total FROM jobs
                WHERE status='succeeded' AND updated_at<? ORDER BY updated_at ASC""",
                (cutoff,),
            ),
        ):
            if used <= target_bytes:
                break
            for row in db.execute(query, params).fetchall():
                db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
                evicted_ids.append(row["id"])
                used -= row["total"]
                freed += int(row["total"] or 0)
                if used <= target_bytes:
                    break
        for job_id in evicted_ids:
            for suffix in (".src", ".out"):
                (self.files / (job_id + suffix)).unlink(missing_ok=True)
        return len(evicted_ids), freed

    def auto_cleanup_if_needed(self, *, force_recent: bool = False) -> tuple[int, int]:
        """Evict oldest finished jobs automatically when coordinator storage exceeds the configured threshold."""
        policy = self.storage_policy()
        if not policy["auto_cleanup"]:
            return 0, 0
        threshold_bytes = max(1, int(policy["threshold_gib"] * GIB))
        target_bytes = int(threshold_bytes * 0.7)
        with self.db() as db:
            used = db.execute("SELECT COALESCE(SUM(input_bytes+result_bytes),0) FROM jobs").fetchone()[0]
            if used <= threshold_bytes:
                return 0, 0
            removed, freed = self._evict_to_target(db, target_bytes, respect_grace=not force_recent)
            if removed == 0 and force_recent and used > threshold_bytes:
                removed, freed = self._evict_to_target(db, target_bytes, respect_grace=False)
        if removed:
            self.save_storage_policy(
                last_cleanup=time.time(),
                last_removed=removed,
                last_freed_bytes=freed,
            )
        return removed, freed

    def maintain(self, startup=False):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            db.execute("DELETE FROM nodes WHERE last_seen<?", (now - LEASE,))
            db.execute(
                "DELETE FROM commands WHERE status IN ('done','failed','cancelled') AND created_at<?",
                (now - 24 * 3600,),
            )
            db.execute(
                """DELETE FROM jobs WHERE status IN ('failed','cancelled','succeeded')
                          AND updated_at<?""",
                (now - RETENTION,),
            )
            live = {r["id"] for r in db.execute("SELECT id FROM jobs")}
            for path in self.files.iterdir():
                if (
                    path.suffix in {".src", ".out"}
                    and path.stem not in live
                    or startup
                    and path.suffix == ".part"
                ):
                    path.unlink(missing_ok=True)
        self.auto_cleanup_if_needed()

    def space(self, db, size, *, incoming=False):
        used = db.execute("SELECT COALESCE(SUM(input_bytes+result_bytes),0) FROM jobs").fetchone()[0]
        # Leave room for at least one maximum-size result on normal deployments.
        reserve = min(2 * GIB, MAX_STORAGE // 8) if incoming else 0
        if used + size + reserve <= MAX_STORAGE:
            return
        # Automatically evict oldest completed/failed/cancelled jobs (never queued/running)
        # to reclaim storage before rejecting uploads with HTTP 507.
        cutoff = time.time() - EVICT_GRACE
        evicted_ids = []
        for query, params in (
            (
                """SELECT id, input_bytes + result_bytes AS total FROM jobs
                WHERE status IN ('failed','cancelled') ORDER BY updated_at ASC""",
                (),
            ),
            (
                """SELECT id, input_bytes + result_bytes AS total FROM jobs
                WHERE status='succeeded' AND updated_at<? ORDER BY updated_at ASC""",
                (cutoff,),
            ),
        ):
            if used + size + reserve <= MAX_STORAGE:
                break
            for row in db.execute(query, params).fetchall():
                db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
                evicted_ids.append(row["id"])
                used -= row["total"]
                if used + size + reserve <= MAX_STORAGE:
                    break
        for job_id in evicted_ids:
            for suffix in (".src", ".out"):
                (self.files / (job_id + suffix)).unlink(missing_ok=True)
        if used + size + reserve > MAX_STORAGE:
            raise HTTPException(507, "队列存储已满，请联系管理员")

    @staticmethod
    def capacity(db, owner):
        active = db.execute(
            """SELECT COUNT(*) FROM jobs WHERE owner=? AND
                            status IN ('queued','running')""",
            (owner,),
        ).fetchone()[0]
        online = db.execute("SELECT COUNT(*) FROM nodes WHERE last_seen>?", (time.time() - LEASE,)).fetchone()[
            0
        ]
        limit = max(MAX_ACTIVE, min(64, online * 2))
        if active >= limit:
            raise HTTPException(429, f"每人最多同时排队或执行 {limit} 个任务")

    def submit(self, owner, name, kind, gpu, options, part):
        job = secrets.token_hex(16)
        now, size = time.time(), part.stat().st_size
        with self.db() as db:
            self.capacity(db, owner)
            self.space(db, size, incoming=True)
            db.execute(
                """INSERT INTO jobs(id,owner,name,kind,gpu,options,status,created_at,updated_at,input_bytes)
                        VALUES(?,?,?,?,?,?,'queued',?,?,?)""",
                (job, owner, name, kind, gpu, json.dumps(options), now, now, size),
            )
            part.replace(self.files / (job + ".src"))
            return show(self.owned(db, owner, job))

    @staticmethod
    def owned(db, owner, job):
        r = db.execute("SELECT * FROM jobs WHERE id=? AND owner=?", (job, owner)).fetchone()
        if not r:
            raise HTTPException(404, "任务不存在或已过期")
        return r

    def cancel(self, owner, job):
        now = time.time()
        with self.db() as db:
            r = self.owned(db, owner, job)
            if r["status"] not in {"queued", "running"}:
                raise HTTPException(409, "任务已结束")
            db.execute(
                """UPDATE jobs SET status='cancelled',updated_at=?,finished_at=?,
                          stop_partial=0,lease=NULL,expires=NULL
                          WHERE id=?""",
                (now, now, job),
            )
            return show(self.owned(db, owner, job))

    @staticmethod
    def _supports_partial(row) -> bool:
        if row["kind"] != "blender":
            return False
        opts = json.loads(row["options"])
        return bool(opts.get("all_frames") or opts.get("frame_end") is not None)

    def request_stop_partial(self, owner, job):
        now = time.time()
        with self.db() as db:
            r = self.owned(db, owner, job)
            if r["status"] != "running":
                raise HTTPException(409, "仅运行中的任务支持提前收尾并取回已渲帧")
            if not self._supports_partial(r):
                raise HTTPException(409, "仅 Blender 序列帧任务支持提前收尾并返回已渲帧")
            if not r["stop_partial"]:
                db.execute("UPDATE jobs SET stop_partial=1,updated_at=? WHERE id=?", (now, job))
            return show(self.owned(db, owner, job))

    def request_stop_partial_admin(self, job):
        now = time.time()
        with self.db() as db:
            r = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if not r:
                raise ValueError("任务不存在或已过期。")
            if r["status"] != "running":
                raise ValueError("仅运行中的任务支持提前收尾并取回已渲帧。")
            if not self._supports_partial(r):
                raise ValueError("仅 Blender 序列帧任务支持提前收尾并返回已渲帧。")
            if not r["stop_partial"]:
                db.execute("UPDATE jobs SET stop_partial=1,updated_at=? WHERE id=?", (now, job))
            return show(db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone(), include_worker=True)

    def cancel_admin(self, job):
        now = time.time()
        with self.db() as db:
            r = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if not r:
                raise ValueError("任务不存在或已过期。")
            if r["status"] not in {"queued", "running"}:
                raise ValueError("任务已结束，无需取消。")
            db.execute(
                """UPDATE jobs SET status='cancelled',updated_at=?,finished_at=?,
                          stop_partial=0,lease=NULL,expires=NULL
                          WHERE id=?""",
                (now, now, job),
            )
            return show(db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone(), include_worker=True)

    def retry_admin(self, job):
        """Requeue a failed or cancelled job whose source .blend is still on coordinator disk."""
        now = time.time()
        with self.db() as db:
            r = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
            if not r:
                raise ValueError("任务不存在或已过期。")
            if r["status"] not in {"failed", "cancelled"}:
                raise ValueError("仅失败或已取消的任务支持重试。")
            src = self.files / (job + ".src")
            if not src.is_file():
                raise ValueError("原场景文件已清理，无法直接重试，请重新提交。")
            out = self.files / (job + ".out")
            out.unlink(missing_ok=True)
            db.execute(
                """UPDATE jobs SET status='queued', attempts=0, error=NULL, log='',
                   stop_partial=0, note='', result_bytes=0,
                   assigned_gpu=NULL, worker=NULL, lease=NULL, expires=NULL,
                   started_at=0, finished_at=0, updated_at=?
                   WHERE id=?""",
                (now, job),
            )
            return show(db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone(), include_worker=True)

    def purge_jobs(self, scope="failed"):
        """Remove finished job records and reclaim disk files ('failed' or 'all_done')."""
        if scope == "failed":
            statuses = ("failed", "cancelled")
        elif scope == "all_done":
            statuses = ("succeeded", "failed", "cancelled")
        else:
            raise ValueError("不支持的清理范围。")
        marks = ",".join("?" for _ in statuses)
        with self.db() as db:
            rows = db.execute(
                f"SELECT id, input_bytes + result_bytes AS total FROM jobs WHERE status IN ({marks})",
                statuses,
            ).fetchall()
            if rows:
                db.execute(f"DELETE FROM jobs WHERE status IN ({marks})", statuses)
            live = {r["id"] for r in db.execute("SELECT id FROM jobs")}
        freed = 0
        for row in rows:
            freed += int(row["total"] or 0)
            for suffix in (".src", ".out"):
                (self.files / (row["id"] + suffix)).unlink(missing_ok=True)
        # Also sweep orphan files not belonging to any live job when doing full cleanup.
        orphan_count = 0
        if scope == "all_done":
            for path in list(self.files.iterdir()):
                if path.suffix in {".src", ".out"} and path.stem not in live:
                    try:
                        freed += path.stat().st_size
                        path.unlink(missing_ok=True)
                        orphan_count += 1
                    except OSError:
                        pass
        return len(rows) + orphan_count, freed

    def jobs(self, limit=100):
        """Return recent jobs for the master desktop console, joined with node metadata."""
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            live = {r["name"]: r for r in db.execute("SELECT name, label, ip FROM nodes")}
            rows = db.execute(
                """SELECT * FROM jobs
                ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END,
                         created_at DESC
                LIMIT ?""",
                (limit,),
            ).fetchall()
        result = []
        for row in rows:
            item = show(row, include_worker=True)
            node = live.get(item["worker"])
            item["worker_label"] = (node["label"] or "") if node else ""
            item["worker_ip"] = (node["ip"] or "") if node else ""
            result.append(item)
        return result

    def pool(self):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            nodes = db.execute(
                """SELECT gpu,kinds,paused,EXISTS(
              SELECT 1 FROM jobs WHERE worker=nodes.name AND status='running') AS busy
              FROM nodes WHERE last_seen>? ORDER BY gpu,name""",
                (now - LEASE,),
            )
            info = [
                {
                    "gpu": n["gpu"],
                    "busy": bool(n["busy"]) or bool(n["paused"]),
                    "kinds": json.loads(n["kinds"]),
                }
                for n in nodes
            ]
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            running_rows = db.execute(
                """SELECT id, name, kind, options, started_at, updated_at
                FROM jobs WHERE status='running' ORDER BY started_at ASC, updated_at ASC"""
            ).fetchall()
            running_jobs = [
                {
                    "id": r["id"],
                    "name": r["name"],
                    "kind": r["kind"],
                    "options": json.loads(r["options"]),
                    "started_at": float(r["started_at"] or r["updated_at"]),
                    "elapsed_sec": max(0.0, round(now - float(r["started_at"] or r["updated_at"]), 1)),
                }
                for r in running_rows
            ]
            return {"nodes": info, "queue": count, "running_jobs": running_jobs}

    def stats(self):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            counts = dict(db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
            used = db.execute("SELECT COALESCE(SUM(input_bytes+result_bytes),0) FROM jobs").fetchone()[0]
            dur_rows = db.execute(
                """SELECT started_at, finished_at, created_at, updated_at FROM jobs
                WHERE status='succeeded' ORDER BY updated_at DESC LIMIT 30"""
            ).fetchall()
        durations = []
        for r in dur_rows:
            s, f = float(r["started_at"] or 0.0), float(r["finished_at"] or 0.0)
            d = (f or float(r["updated_at"])) - s if s > 0 else float(r["updated_at"]) - float(r["created_at"])
            if d >= 0:
                durations.append(d)
        avg_dur = round(sum(durations) / len(durations), 1) if durations else 0.0
        policy = self.storage_policy()
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("running", 0),
            "succeeded": counts.get("succeeded", 0),
            "failed": counts.get("failed", 0),
            "cancelled": counts.get("cancelled", 0),
            "avg_duration_sec": avg_dur,
            "storage_used_bytes": used,
            "storage_max_bytes": MAX_STORAGE,
            "storage_policy": policy,
        }

    def enqueue_command(self, worker: str, action: str) -> str:
        if action not in WORKER_ACTIONS:
            raise ValueError(f"不支持的节点指令：{action}")
        now = time.time()
        cmd_id = secrets.token_hex(12)
        with self.db() as db:
            row = db.execute(
                "SELECT role, hash FROM keys WHERE name=?", (worker,)
            ).fetchone()
            if not row or row["role"] != "worker" or row["hash"].startswith("revoked-"):
                raise ValueError(f"未找到在线或已注册的节点 {worker}。")
            if action == "pause":
                db.execute("UPDATE nodes SET paused=1 WHERE name=?", (worker,))
            elif action == "resume":
                db.execute("UPDATE nodes SET paused=0 WHERE name=?", (worker,))
            # Deduplicate queued same-action commands for this worker.
            db.execute(
                "UPDATE commands SET status='cancelled' WHERE worker=? AND action=? AND status='pending'",
                (worker, action),
            )
            db.execute(
                "INSERT INTO commands(id,worker,action,created_at,status,result) VALUES(?,?,?,?,'pending','')",
                (cmd_id, worker, action, now),
            )
        return cmd_id

    def ack_command(self, worker: str, cmd_id: str, *, ok: bool = True, message: str = "") -> None:
        now = time.time()
        note = (message or ("执行成功" if ok else "执行失败"))[:240]
        with self.db() as db:
            row = db.execute(
                "SELECT action FROM commands WHERE id=? AND worker=?", (cmd_id, worker)
            ).fetchone()
            if not row:
                raise HTTPException(404, "指令不存在或不属于该节点")
            db.execute(
                "UPDATE commands SET status=?, result=? WHERE id=?",
                ("done" if ok else "failed", note, cmd_id),
            )
            action = row["action"]
            if action == "pause" and ok:
                db.execute("UPDATE nodes SET paused=1, status_note=? WHERE name=?", (note, worker))
            elif action == "resume" and ok:
                db.execute("UPDATE nodes SET paused=0, status_note=? WHERE name=?", (note, worker))
            elif action == "cleanup" and ok:
                db.execute(
                    "UPDATE nodes SET last_cleanup=?, status_note=? WHERE name=?", (now, note, worker)
                )
            else:
                db.execute("UPDATE nodes SET status_note=? WHERE name=?", (note, worker))

    def workers(self):
        """Return registered worker credentials joined with live node telemetry and pending commands."""
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            registered = db.execute(
                "SELECT name FROM keys WHERE role='worker' AND hash NOT LIKE 'revoked-%' ORDER BY name"
            ).fetchall()
            live = {r["name"]: r for r in db.execute("SELECT * FROM nodes")}
            running = {
                r["worker"]: r
                for r in db.execute(
                    "SELECT worker, id, name, options, started_at, updated_at FROM jobs WHERE status='running'"
                )
                if r["worker"]
            }
            pending_cmds = {}
            for c in db.execute(
                "SELECT worker, action FROM commands WHERE status IN ('pending','sent') ORDER BY created_at ASC"
            ):
                pending_cmds.setdefault(c["worker"], []).append(c["action"])
        rows = []
        for entry in registered:
            name = entry["name"]
            node = live.get(name)
            online = bool(node and node["last_seen"] > now - LEASE)
            active_job = running.get(name)
            job_started = float(active_job["started_at"] or active_job["updated_at"]) if active_job else 0.0
            rows.append(
                {
                    "name": name,
                    "online": online,
                    "busy": active_job is not None,
                    "paused": bool(node["paused"]) if node else False,
                    "job": active_job["name"] if active_job else "",
                    "job_id": active_job["id"] if active_job else "",
                    "job_options": json.loads(active_job["options"]) if active_job else {},
                    "job_started_at": job_started,
                    "job_elapsed_sec": max(0.0, round(now - job_started, 1)) if active_job else 0.0,
                    "gpu": node["gpu"] if node else "LOCAL",
                    "label": (node["label"] or "") if node else "",
                    "platform": (node["platform"] or "windows") if node else "windows",
                    "ip": (node["ip"] or "") if node else "",
                    "blender": (node["blender"] or "") if node else "",
                    "disk_free_gb": float(node["disk_free_gb"] or 0.0) if node else 0.0,
                    "version": (node["version"] or "") if node else "",
                    "uptime_sec": float(node["uptime_sec"] or 0.0) if node else 0.0,
                    "last_cleanup": float(node["last_cleanup"] or 0.0) if node else 0.0,
                    "status_note": (node["status_note"] or "") if node else "",
                    "pending_commands": pending_cmds.get(name, []),
                    "kinds": json.loads(node["kinds"]) if node and node["kinds"] else [],
                    "last_seen": node["last_seen"] if node else 0,
                }
            )
        return rows

    def claim(
        self,
        worker,
        gpu,
        kinds,
        *,
        label="",
        platform="",
        ip="",
        blender="",
        disk_free_gb=0.0,
        version="",
        uptime_sec=0.0,
        last_cleanup=0.0,
        paused=None,
        status_note=None,
    ):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            prev = db.execute(
                "SELECT paused, last_cleanup, status_note, ip FROM nodes WHERE name=?", (worker,)
            ).fetchone()
            eff_paused = int(prev["paused"]) if prev else int(bool(paused))
            eff_cleanup = max(float(last_cleanup or 0.0), float(prev["last_cleanup"] or 0.0) if prev else 0.0)
            eff_note = (
                status_note[:240]
                if status_note
                else (prev["status_note"] if prev else "")
            )
            eff_ip = ip[:45] if ip else (prev["ip"] if prev else "")
            db.execute(
                """INSERT OR REPLACE INTO nodes(
                    name,gpu,kinds,last_seen,label,platform,ip,paused,
                    blender,disk_free_gb,version,uptime_sec,last_cleanup,status_note
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    worker,
                    gpu,
                    json.dumps(kinds),
                    now,
                    label[:96],
                    platform[:24],
                    eff_ip,
                    eff_paused,
                    blender[:128],
                    float(disk_free_gb or 0.0),
                    version[:32],
                    float(uptime_sec or 0.0),
                    eff_cleanup,
                    eff_note,
                ),
            )
            if db.execute("SELECT 1 FROM jobs WHERE worker=? AND status='running'", (worker,)).fetchone():
                return None
            # Expire stale unacked 'sent' commands so a crashed worker recovers cleanly.
            db.execute(
                "UPDATE commands SET status='failed', result='执行超时' WHERE worker=? AND status='sent' AND created_at<?",
                (worker, now - 120),
            )
            cmd_row = db.execute(
                "SELECT id, action FROM commands WHERE worker=? AND status='pending' ORDER BY created_at ASC LIMIT 1",
                (worker,),
            ).fetchone()
            if cmd_row:
                db.execute("UPDATE commands SET status='sent' WHERE id=?", (cmd_row["id"],))
                return {"command": {"id": cmd_row["id"], "action": cmd_row["action"]}}
            if eff_paused:
                return None
            # Coordinator-side stability protection: skip dispatching to a node with < 2 GB free disk.
            if disk_free_gb and 0 < float(disk_free_gb) < 2.0:
                return None
            marks = ",".join("?" for _ in kinds)
            row = db.execute(
                f"""SELECT * FROM jobs WHERE status='queued'
                AND kind IN ({marks}) AND (gpu=? OR (gpu='auto' AND ?!='CPU'))
                ORDER BY created_at ASC LIMIT 1""",
                (*kinds, gpu, gpu),
            ).fetchone()
            if not row:
                return None
            lease = secrets.token_hex(24)
            db.execute(
                """UPDATE jobs SET status='running',attempts=attempts+1,worker=?,assigned_gpu=?,
                       lease=?,expires=?,started_at=?,finished_at=0,updated_at=? WHERE id=?""",
                (worker, gpu, lease, now + LEASE, now, now, row["id"]),
            )
            return {
                "id": row["id"],
                "kind": row["kind"],
                "options": json.loads(row["options"]),
                "input_bytes": row["input_bytes"],
                "lease": lease,
            }

    @staticmethod
    def leased(db, worker, job, lease):
        row = db.execute(
            """SELECT * FROM jobs WHERE id=? AND status='running'
                            AND worker=? AND lease=? AND expires>?""",
            (job, worker, lease, time.time()),
        ).fetchone()
        if not row:
            raise HTTPException(409, "任务已取消、租约已过期或不属于该节点")
        return row

    def renew(self, worker, job, lease):
        now = time.time()
        with self.db() as db:
            row = self.leased(db, worker, job, lease)
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (now + LEASE, job))
            db.execute("UPDATE nodes SET last_seen=? WHERE name=?", (now, worker))
            return bool(row["stop_partial"])

    def finish(self, worker, job, lease, *, part=None, error=None, log=None, note=None):
        with self.db() as db:
            self.leased(db, worker, job, lease)
            size = 0
            if part is not None:
                size = part.stat().st_size
                self.space(db, size)
                part.replace(self.files / (job + ".out"))
            now = time.time()
            clean_log = str(log or "")[-MAX_LOG_CHARS:] if error else ""
            clean_note = str(note or "").strip()[:300]
            db.execute(
                """UPDATE jobs SET status=?,updated_at=?,finished_at=?,error=?,log=?,
                          stop_partial=0,note=?,result_bytes=?,lease=NULL,expires=NULL
                          WHERE id=?""",
                ("failed" if error else "succeeded", now, now, error, clean_log, clean_note, size, job),
            )
        self.auto_cleanup_if_needed()
