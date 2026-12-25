"""Personal pairing and pinning in isolated temporary local state."""

import base64
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import HTTPException

from farm import identity, pairing
from farm.store import Queue, digest


@pytest.fixture
def q(tmp_path):
    return Queue(tmp_path)


def test_only_digests_persist_redeem_once(q):
    code = pairing.issue(q, "Laptop_1")
    assert re.fullmatch(r"[0-9A-Za-z_-]{32}", code)
    with q.db() as db:
        assert db.execute("SELECT hash FROM pairings").fetchone()[0] == digest(code)
    assert code.encode() not in (q.path / "queue.sqlite3").read_bytes()
    assert pairing.devices(q) == ["Laptop_1"]
    with pytest.raises(ValueError):
        pairing.issue(q, "Laptop_1")
    with pytest.raises(ValueError):
        pairing.exchange(q, "0" * 32)
    token = pairing.exchange(Queue(q.path), code)
    assert token.startswith("rf_")
    assert token.encode() not in (q.path / "queue.sqlite3").read_bytes()
    assert q.auth(token, "member") == "pc-Laptop_1"
    assert pairing.devices(q) == ["Laptop_1"]
    with pytest.raises(ValueError) as err:
        pairing.exchange(q, code)
    assert code not in str(err.value)
    with pytest.raises(ValueError):
        pairing.issue(q, "Laptop_1")


def test_simultaneous_redemption_is_atomic(q):
    code = pairing.issue(q, "desktop")

    def redeem(_):
        try:
            return pairing.exchange(q, code)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        tokens = list(filter(None, pool.map(redeem, range(12))))
    assert len(tokens) == 1 and q.auth(tokens[0], "member") == "pc-desktop"


def test_exact_expiry_and_reissue(q, monkeypatch):
    now = 1000
    monkeypatch.setattr(pairing, "time", SimpleNamespace(time=lambda: now))
    short = pairing.issue(q, "short")
    now += 1
    long = pairing.issue(q, "long")
    now += 599
    with pytest.raises(ValueError):
        pairing.exchange(q, short)
    assert pairing.devices(q) == ["long"]
    assert pairing.issue(q, "short") != short
    token = pairing.exchange(q, long)
    now += 601
    assert q.auth(token, "member") == "pc-long"
    assert pairing.devices(q) == ["long"]


def test_revoke_pending_and_reissue_does_not_touch_local_jobs(q):
    master = q.key("local", "member")
    pending = pairing.issue(q, "one")
    pairing.revoke(q, "one")
    with pytest.raises(ValueError):
        pairing.exchange(q, pending)
    token = pairing.exchange(q, pairing.issue(q, "one"))
    path = q.path / "sample"
    path.write_bytes(b"sample")
    job = q.submit("local", "test.mov", "ffmpeg", "L4", {}, path)
    assignment = q.claim("test", "L4", ["ffmpeg"])
    pairing.revoke(q, "one")
    with pytest.raises(HTTPException) as e:
        q.auth(token, "member")
    assert e.value.status_code == 401
    assert q.auth(master, "member") == "local"
    with q.db() as db:
        assert q.leased(db, "test", job["id"], assignment["lease"])["owner"] == "local"
    assert pairing.devices(q) == []
    replacement = pairing.exchange(q, pairing.issue(q, "one"))
    assert replacement != token and q.auth(replacement, "member") == "pc-one"


def test_existing_key_cannot_be_overwritten_during_pairing(q):
    code = pairing.issue(q, "frozen")
    old = q.key("pc-frozen", "worker")
    with pytest.raises(ValueError):
        pairing.exchange(q, code)
    pairing.revoke(q, "frozen")
    assert q.auth(old, "worker") == "pc-frozen"
    with pytest.raises(ValueError):
        pairing.issue(q, "frozen")
    assert pairing.devices(q) == []


@pytest.mark.parametrize("bad", ["", "bad!", "../data", "内网", "x" * 33, "trailing\n", None, 123])
def test_validate(q, bad):
    for operation in [pairing.issue, pairing.revoke, pairing.exchange]:
        with pytest.raises(ValueError):
            operation(q, bad)


def test_curl_pin_matches_spki_and_survives_renewal(tmp_path):
    host = "10.1.2.3"
    cert, key = identity.ensure_cert(tmp_path, host)
    private = serialization.load_pem_private_key(key.read_bytes(), password=None)
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pin = pairing.spki(cert)
    assert pin == "sha256//" + base64.b64encode(hashlib.sha256(der).digest()).decode("ascii")
    before = identity.fingerprint(cert)
    with patch.object(identity, "datetime") as clock:
        clock.now.return_value = datetime.now(UTC) + timedelta(days=176)
        identity.ensure_cert(tmp_path, host)
    assert before != identity.fingerprint(cert)
    assert pairing.spki(cert) == pin
