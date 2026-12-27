"""One coordinator process. All claims and terminal transitions take an SQLite write lock."""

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
LEASE = 90
MAX_TRIES = 3
MAX_ACTIVE = 5
MAX_STORAGE = max(4, int(os.getenv("FARM_MAX_STORAGE_GIB", "64"))) * GIB
RETENTION = 72 * 3600
EVICT_GRACE = 600  # Keep freshly finished results at least 10 minutes before LRU eviction.


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def show(row):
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
    return {**{k: row[k] for k in fields}, "options": json.loads(row["options"])}


class Queue:
    def __init__(self, directory: Path):
        self.path = directory.resolve()
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.files = self.path / "files"
        self.files.mkdir(mode=0o700, exist_ok=True)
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
              attempts INTEGER DEFAULT 0, error TEXT);
            CREATE INDEX IF NOT EXISTS by_status ON jobs(status, created_at);
            CREATE INDEX IF NOT EXISTS by_member ON jobs(owner, created_at);
            CREATE TABLE IF NOT EXISTS nodes(
              name TEXT PRIMARY KEY, gpu TEXT, kinds TEXT, last_seen REAL,
              label TEXT DEFAULT '', platform TEXT DEFAULT '');
            """)
            cols = {r["name"] for r in db.execute("PRAGMA table_info(nodes)")}
            if "label" not in cols:
                db.execute("ALTER TABLE nodes ADD COLUMN label TEXT DEFAULT ''")
            if "platform" not in cols:
                db.execute("ALTER TABLE nodes ADD COLUMN platform TEXT DEFAULT ''")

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
            assigned_gpu=NULL,worker=NULL,lease=NULL,expires=NULL,updated_at=?
            WHERE status='running' AND expires<=?""",
            (MAX_TRIES, MAX_TRIES, now, now),
        )

    def maintain(self, startup=False):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            db.execute("DELETE FROM nodes WHERE last_seen<?", (now - LEASE,))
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
        online = db.execute("SELECT COUNT(*) FROM nodes WHERE last_seen>?", (time.time() - LEASE,)).fetchone()[0]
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
        with self.db() as db:
            r = self.owned(db, owner, job)
            if r["status"] not in {"queued", "running"}:
                raise HTTPException(409, "任务已结束")
            db.execute(
                """UPDATE jobs SET status='cancelled',updated_at=?,lease=NULL,expires=NULL
                          WHERE id=?""",
                (time.time(), job),
            )
            return show(self.owned(db, owner, job))

    def pool(self):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            nodes = db.execute(
                """SELECT gpu,kinds,EXISTS(
              SELECT 1 FROM jobs WHERE worker=nodes.name AND status='running') AS busy
              FROM nodes WHERE last_seen>? ORDER BY gpu,name""",
                (now - LEASE,),
            )
            info = [
                {"gpu": n["gpu"], "busy": bool(n["busy"]), "kinds": json.loads(n["kinds"])} for n in nodes
            ]
            count = db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            return {"nodes": info, "queue": count}

    def workers(self):
        """Return registered worker credentials joined with live node heartbeats."""
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            registered = db.execute(
                "SELECT name FROM keys WHERE role='worker' AND hash NOT LIKE 'revoked-%' ORDER BY name"
            ).fetchall()
            live = {r["name"]: r for r in db.execute("SELECT * FROM nodes")}
            running = {
                r["worker"]: r["name"]
                for r in db.execute("SELECT worker, name FROM jobs WHERE status='running'")
                if r["worker"]
            }
        rows = []
        for entry in registered:
            name = entry["name"]
            node = live.get(name)
            online = bool(node and node["last_seen"] > now - LEASE)
            rows.append(
                {
                    "name": name,
                    "online": online,
                    "busy": name in running,
                    "job": running.get(name, ""),
                    "gpu": node["gpu"] if node else "LOCAL",
                    "label": (node["label"] or "") if node else "",
                    "platform": (node["platform"] or "windows") if node else "windows",
                    "kinds": json.loads(node["kinds"]) if node and node["kinds"] else [],
                    "last_seen": node["last_seen"] if node else 0,
                }
            )
        return rows

    def claim(self, worker, gpu, kinds, *, label="", platform=""):
        now = time.time()
        with self.db() as db:
            self.reclaim(db, now)
            if db.execute("SELECT 1 FROM jobs WHERE worker=? AND status='running'", (worker,)).fetchone():
                return None
            db.execute(
                "INSERT OR REPLACE INTO nodes(name,gpu,kinds,last_seen,label,platform) VALUES(?,?,?,?,?,?)",
                (worker, gpu, json.dumps(kinds), now, label[:96], platform[:24]),
            )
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
                       lease=?,expires=?,updated_at=? WHERE id=?""",
                (worker, gpu, lease, now + LEASE, now, row["id"]),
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
            self.leased(db, worker, job, lease)
            db.execute("UPDATE jobs SET expires=? WHERE id=?", (now + LEASE, job))
            db.execute("UPDATE nodes SET last_seen=? WHERE name=?", (now, worker))

    def finish(self, worker, job, lease, *, part=None, error=None):
        with self.db() as db:
            self.leased(db, worker, job, lease)
            size = 0
            if part is not None:
                size = part.stat().st_size
                self.space(db, size)
                part.replace(self.files / (job + ".out"))
            db.execute(
                """UPDATE jobs SET status=?,updated_at=?,error=?,result_bytes=?,lease=NULL,expires=NULL
                          WHERE id=?""",
                ("failed" if error else "succeeded", time.time(), error, size, job),
            )
