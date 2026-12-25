"""Device tests use a temporary leaf and TLS server on IPv4 loopback only."""

import http.client
import json
import ssl
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from docs import device
from farm.identity import ensure_cert, fingerprint

LOCAL = "127.0.0.1"
ID = "a" * 32


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self):
        self.server.seen.append((self.path, self.headers))
        data = self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Set-Cookie", "unexpected")
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_DELETE = do_POST = respond


@contextmanager
def running(server):
    with server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=1)


def bundle(path, cert, url, fp=None):
    (path / "connection.json").write_text(json.dumps({"url": url, "fingerprint": fp or fingerprint(cert)}))
    (path / "server.pem").write_bytes(cert.read_bytes())
    return device.load_target(path)


@contextmanager
def tls(tmp_path, address=LOCAL):
    cert, key = ensure_cert(tmp_path / "certs", address)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    remote = ThreadingHTTPServer((LOCAL, 0), Echo)
    remote.seen = []
    remote.socket = context.wrap_socket(remote.socket, server_side=True)
    with running(remote):
        yield remote, bundle(tmp_path, cert, f"https://{LOCAL}:{remote.server_port}")


def call(server, path, method="GET", data=None, **headers):
    c = http.client.HTTPConnection(LOCAL, server.server_port, timeout=5)
    try:
        c.request(method, path, data, headers)
        r = c.getresponse()
        assert not r.getheader("Set-Cookie")
        return r.status, r.read()
    finally:
        c.close()


def test_proxy_routes_and_limits(tmp_path):
    with tls(tmp_path) as (remote, target), running(device.build_server(target)) as local:
        assert local.server_address[0] == LOCAL and local.server_port > 0
        for path in [
            "/",
            "/healthz",
            "/docs",
            "/openapi.json",
            "/static/app.js",
            "/static-offline-docs/swagger-ui-bundle.js",
            "/v1/pool",
            "/v1/jobs",
            "/v1/jobs/" + ID + "/result",
        ]:
            assert call(local, path) == (200, b"ok")
        assert call(local, "/v1/jobs/" + ID, "DELETE") == (200, b"ok")
        payload = b"ab" * (3 * device.BLOCK + 11)
        path = "/v1/jobs?kind=ffmpeg&name=%E7%89%87.mp4"
        headers = {
            "Origin": f"http://{LOCAL}:{local.server_port}",
            "Authorization": "Bearer test",
            "X-Forwarded-For": "10.0.0.1",
            "Cookie": "unexpected",
            "Content-Type": "application/octet-stream",
        }
        assert call(local, path, "POST", payload, **headers) == (200, payload)
        seen_path, seen_headers = remote.seen[-1]
        assert seen_path == path
        assert seen_headers["Host"] == f"{LOCAL}:{remote.server_port}"
        assert seen_headers["Authorization"] == "Bearer test"
        for h in ["X-Forwarded-For", "Origin", "Cookie"]:
            assert h not in seen_headers
        n = len(remote.seen)
        assert call(local, "/", Host="untrusted.invalid")[0] == 403
        assert call(local, "/", Origin="null")[0] == 403
        assert call(local, "/v1/jobs", "POST", b"x")[0] == 415
        for path in ["/internal/claim", "/static/../internal", "/v1/%2e%2e/internal", "https://example.org/"]:
            assert call(local, path, Host=f"{LOCAL}:{local.server_port}")[0] == 404
        assert len(remote.seen) == n


def test_mismatched_pin_stops_before_sending_headers(tmp_path):
    with (
        tls(tmp_path) as (remote, target),
        running(device.build_server(replace(target, fingerprint="e" * 64))) as local,
    ):
        assert call(local, "/v1/pool", Authorization="Bearer abc")[0] == 502
        assert remote.seen == []


def test_certificate_name_mismatch(tmp_path):
    with tls(tmp_path, "10.0.0.1") as (remote, target), running(device.build_server(target)) as local:
        assert call(local, "/v1/pool")[0] == 502
        assert remote.seen == []


def test_bundle_restricts_address_and_cert(tmp_path):
    cert, _ = ensure_cert(tmp_path / "certs", LOCAL)
    for url in [
        "http://10.0.0.1",
        "https://example.invalid",
        "https://8.8.8.8",
        "https://u:p@10.0.0.1",
        "https://10.0.0.1/v1/",
    ]:
        with pytest.raises(ValueError):
            bundle(tmp_path, cert, url)
    with pytest.raises(ValueError):
        bundle(tmp_path, cert, "https://10.0.0.1", "0" * 64)
