"""One-time enrollments for the owner's personal devices."""

import base64
import hashlib
import re
import secrets
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .store import Queue, digest

TTL = 600
INVALID = "配对码无效、已过期或已领取。请在主机上重新配对。"


def spki(certfile: Path) -> str:
    """Return the leaf's public key pin for curl --pinnedpubkey."""
    cert = x509.load_pem_x509_certificate(certfile.read_bytes())
    der = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return "sha256//" + base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")


def _name(device: str) -> str:
    if not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", device):
        raise ValueError("设备名限 1–32 位英文字母、数字、下划线或短横线。")
    return "pc-" + device


def _prepare(db):
    # Keep table creation, expiry, redemption and key activation inside q.db()'s write lock.
    db.execute("""CREATE TABLE IF NOT EXISTS pairings(
        name TEXT PRIMARY KEY, hash TEXT UNIQUE NOT NULL, expires REAL NOT NULL)""")
    db.execute("DELETE FROM pairings WHERE expires<=?", (time.time(),))


def _available(db, name):
    row = db.execute("SELECT role,hash FROM keys WHERE name=?", (name,)).fetchone()
    return row is None or (row["role"] == "member" and row["hash"] == "revoked-" + name)


def issue(q: Queue, device: str) -> str:
    """Reserve a unique device name for ten minutes. Only the digest is persisted."""
    name = _name(device)
    with q.db() as db:
        _prepare(db)
        if not _available(db, name) or db.execute("SELECT 1 FROM pairings WHERE name=?", (name,)).fetchone():
            raise ValueError("该设备已配对或正在等待领取。请先撤销旧配对，或使用其他设备名。")
        code = secrets.token_urlsafe(24)
        db.execute("INSERT INTO pairings VALUES (?,?,?)", (name, digest(code), time.time() + TTL))
    return code


def exchange(q: Queue, code: str) -> str:
    if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", code):
        raise ValueError(INVALID)
    with q.db() as db:
        _prepare(db)
        pending = db.execute("SELECT name FROM pairings WHERE hash=?", (digest(code),)).fetchone()
        if not pending or not _available(db, pending["name"]):
            raise ValueError(INVALID)
        name = pending["name"]
        token = "rf_" + secrets.token_urlsafe(32)
        db.execute("DELETE FROM pairings WHERE name=?", (name,))
        db.execute(
            """INSERT INTO keys(name,role,hash) VALUES(?, 'member', ?)
                       ON CONFLICT(name) DO UPDATE SET hash=excluded.hash""",
            (name, digest(token)),
        )
    return token


def devices(q: Queue) -> list[str]:
    with q.db() as db:
        _prepare(db)
        names = db.execute("""SELECT name FROM pairings UNION
            SELECT name FROM keys WHERE role='member' AND name GLOB 'pc-?*'
            AND hash!='revoked-'||name ORDER BY name""")
        return [row["name"][3:] for row in names]


def revoke(q: Queue, device: str) -> None:
    """Stop pending or future access from this device, leaving the owner's jobs intact."""
    name = _name(device)
    with q.db() as db:
        _prepare(db)
        deleted = db.execute("DELETE FROM pairings WHERE name=?", (name,)).rowcount
        changed = db.execute(
            """UPDATE keys SET hash='revoked-'||name
            WHERE name=? AND role='member' AND hash!='revoked-'||name""",
            (name,),
        ).rowcount
        if not deleted and not changed:
            raise ValueError("该设备未配对，或配对已过期、撤销。")
