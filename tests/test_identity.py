"""TLS handshake over memory BIOs only. No network or system trust changes."""

import hashlib
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography import x509

from farm import identity

IP = "10.10.1.17"
SECOND = "10.10.1.18"


def handshake(certfile, keyfile, host):
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certfile, keyfile)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cafile=certfile)
    rx, tx = ssl.MemoryBIO(), ssl.MemoryBIO()
    a = server.wrap_bio(rx, tx, server_side=True)
    b = client.wrap_bio(tx, rx, server_hostname=host)
    outstanding = [b, a]
    for _ in range(10):
        for peer in outstanding[:]:
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                continue
            outstanding.remove(peer)
        if not outstanding:
            return b.getpeercert(binary_form=True)
    pytest.fail("TLS handshake did not complete")


def test_handshake_and_fingerprint(tmp_path):
    cert, key = identity.ensure_cert(tmp_path, IP)
    signed = x509.load_pem_x509_certificate(cert.read_bytes())
    assert signed.not_valid_after_utc - signed.not_valid_before_utc == timedelta(days=180)
    assert signed.signature_hash_algorithm.name == "sha256"
    assert not signed.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    san = signed.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.value.get_values_for_type(x509.IPAddress) == [IPv4Address(IP)]
    assert key.stat().st_mode & 0o777 == 0o600
    peer = handshake(cert, key, IP)
    assert hashlib.sha256(peer).hexdigest() == identity.fingerprint(cert)
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(cert, key, SECOND)


def test_stable_pair_under_concurrency(tmp_path):
    def open_one(_):
        cert, key = identity.ensure_cert(tmp_path, IP)
        return cert, key, identity.fingerprint(cert)

    with ThreadPoolExecutor(max_workers=4) as pool:
        observed = list(pool.map(open_one, range(12)))
    assert len(set(observed)) == 1
    other, other_key = identity.ensure_cert(tmp_path, SECOND)
    assert other != observed[0][0] and other_key != observed[0][1]
    assert identity.fingerprint(other) != observed[0][2]


def test_renewal_window_preserves_key(tmp_path):
    cert, key = identity.ensure_cert(tmp_path, IP)
    original = identity.fingerprint(cert)
    original_key = key.read_bytes()
    now = datetime.now(UTC)
    with patch.object(identity, "datetime") as clock:
        clock.now.return_value = now + timedelta(days=174)
        assert identity.ensure_cert(tmp_path, IP) == (cert, key)
        assert identity.fingerprint(cert) == original
        clock.now.return_value = now + timedelta(days=176)
        assert identity.ensure_cert(tmp_path, IP) == (cert, key)
        assert identity.fingerprint(cert) != original
        assert key.read_bytes() == original_key


@pytest.mark.parametrize("damage", ["permissions", "key-swap", "other-cert", "unrelated", "symlink"])
def test_refuse_bad_pairs_without_modification(tmp_path, damage):
    cert, key = identity.ensure_cert(tmp_path, IP)
    other, other_key = identity.ensure_cert(tmp_path, SECOND)
    if damage == "permissions":
        key.chmod(0o644)
    elif damage == "key-swap":
        key.write_bytes(other_key.read_bytes())
    elif damage == "other-cert":
        cert.write_bytes(other.read_bytes())
        key.write_bytes(other_key.read_bytes())
    elif damage == "unrelated":
        cert.write_text("Some unrelated file", encoding="utf-8")
    else:
        key.unlink()
        key.symlink_to(other_key)
    before = (cert.read_bytes(), key.read_bytes())
    with pytest.raises(ValueError):
        identity.ensure_cert(tmp_path, IP)
    assert (cert.read_bytes(), key.read_bytes()) == before


def test_invalid_address_and_existing_directory_link(tmp_path):
    with pytest.raises(ValueError):
        identity.ensure_cert(tmp_path, "../../../other")
    elsewhere = Path(tmp_path / "somewhere")
    elsewhere.mkdir()
    (tmp_path / IP).symlink_to(elsewhere)
    with pytest.raises(ValueError):
        identity.ensure_cert(tmp_path, IP)
    assert not list(elsewhere.iterdir())
