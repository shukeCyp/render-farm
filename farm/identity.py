"""Private per-address TLS identities for one operator's computers."""

import fcntl
import os
import stat
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec


def fingerprint(certfile: Path) -> str:
    """Return the SHA-256 fingerprint of the DER certificate as lowercase hex."""
    return x509.load_pem_x509_certificate(certfile.read_bytes()).fingerprint(hashes.SHA256()).hex()


def _issue(key, subject, ip, now):
    start = now - timedelta(minutes=5)
    public = key.public_key()
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(start + timedelta(days=180))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public), critical=False)
        .sign(key, hashes.SHA256())
    )


def _read_pair(certfile, keyfile, subject, ip):
    for path in (certfile, keyfile):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError(f"证书或密钥文件类型、所有者异常，已停止。{path}")
        if info.st_mode & (0o077 if path == keyfile else 0o022):
            raise ValueError(f"文件权限过宽，请检查后设为 600。{path}")
    try:
        key = serialization.load_pem_private_key(keyfile.read_bytes(), password=None)
        cert = x509.load_pem_x509_certificate(certfile.read_bytes())
        cert.verify_directly_issued_by(cert)
        ext = cert.extensions.get_extension_for_class
        valid = (
            cert.subject == subject
            and isinstance(key, ec.EllipticCurvePrivateKey)
            and isinstance(key.curve, ec.SECP256R1)
            and cert.public_key() == key.public_key()
            and ext(x509.SubjectAlternativeName).value == x509.SubjectAlternativeName([x509.IPAddress(ip)])
            and not ext(x509.BasicConstraints).value.ca
            and list(ext(x509.ExtendedKeyUsage).value) == [x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]
        )
    except (InvalidSignature, TypeError, ValueError, UnsupportedAlgorithm, x509.ExtensionNotFound) as exc:
        raise ValueError("已有证书或密钥无效，未覆盖任何文件。") from exc
    if not valid:
        raise ValueError("已有证书、地址和密钥不匹配，未覆盖任何文件。")
    return cert, key


def ensure_cert(folder: Path, host: str) -> tuple[Path, Path]:
    """Create or reuse a server leaf. Renew valid matching pairs within five days of expiry."""
    ip = IPv4Address(host)
    subject = x509.Name(
        [
            x509.NameAttribute(x509.NameOID.ORGANIZATION_NAME, "Personal Render Farm"),
            x509.NameAttribute(x509.NameOID.COMMON_NAME, str(ip)),
        ]
    )
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    pair = folder / str(ip)
    certfile, keyfile = pair / "server.pem", pair / "server.key"
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Coordinate concurrent launches before the coordinator has taken its own lock.
        fcntl.flock(lock, fcntl.LOCK_EX)
        root = os.fstat(lock)
        if root.st_uid != os.getuid() or root.st_mode & 0o022:
            raise ValueError("证书存储目录须归当前用户所有且不可由其他用户写入。")
        now = datetime.now(UTC)
        existing = os.path.lexists(pair)
        if existing:
            info = pair.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError(f"证书子目录必须归当前用户所有且权限为 700。{pair}")
            cert, key = _read_pair(certfile, keyfile, subject, ip)
            if now < cert.not_valid_before_utc:
                raise ValueError("证书尚未生效，请核对系统日期和时间。")
            if cert.not_valid_after_utc > now + timedelta(days=5):
                return certfile, keyfile
        else:
            key = ec.generate_private_key(ec.SECP256R1())
        cert = _issue(key, subject, ip, now)
        with TemporaryDirectory(dir=folder) as tmp:
            stage = Path(tmp)
            public = stage / certfile.name
            public.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            public.chmod(0o600)
            if existing:
                # The key stays unchanged, so readers always see a matching pair.
                public.replace(certfile)
            else:
                private = stage / keyfile.name
                private.write_bytes(
                    key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                )
                private.chmod(0o600)
                stage.rename(pair)
        return certfile, keyfile
    finally:
        os.close(lock)
