"""End-to-end agent checks on an isolated loopback HTTPS server. No GPU or account."""

import ast
import hashlib
import json
import os
import ssl
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qsl

import pytest

from docs import render_agent as agent
from farm.identity import ensure_cert, fingerprint

CODE = "temporary-demo-code"
TOKEN = "rf_test_token_only"
JOB = "e" * 32
RESULT = b"test-render-output"


class MockFarm(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self):
        url = self.path.split("?", 1)[0]
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, url, body))
        pair = url == "/v1/pair"
        content_type = "application/json"
        status = 200
        job = {"id": JOB, "kind": self.server.kind, "status": "succeeded", "result_bytes": len(RESULT)}
        if self.server.redirect:
            status = 302
            data = {}
        elif self.headers.get("Authorization") != "Bearer " + (CODE if pair else TOKEN):
            status = 401
            data = {}
        elif pair:
            data = {"token": TOKEN}
        elif url == "/v1/pool":
            data = {
                "mode": "mine",
                "queue": 1,
                "nodes": [{"gpu": "T4", "busy": False}, {"gpu": "L4", "busy": True}],
            }
        elif url == "/v1/check":
            assert self.headers.get_content_type() == "application/octet-stream"
            data = {"ok": True, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
            if self.server.corrupt:
                data["sha256"] = "0" * 64
        elif url == "/v1/sample.blend":
            data = self.server.sample
            content_type = "application/octet-stream"
        elif url == "/v1/jobs":
            if self.command == "POST":
                params = dict(parse_qsl(self.path.partition("?")[2]))
                self.server.params.append(params)
                self.server.kind = job["kind"] = params["kind"]
                if self.server.delayed:
                    job["status"] = "queued"
                data = job
            else:
                data = [job]
        elif url == "/v1/jobs/" + JOB:
            data = job
        elif url == "/v1/jobs/" + JOB + "/result":
            data = RESULT[:-1] if self.server.corrupt else RESULT
            content_type = "application/octet-stream"
        else:
            status = 404
            data = {}
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        if self.server.redirect:
            self.send_header("Location", "/v1/jobs")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_DELETE = answer


@pytest.fixture
def farm(tmp_path):
    cert, key = ensure_cert(tmp_path / "tls", "127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), MockFarm) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.calls = []
        server.params = []
        server.kind = "ffmpeg"
        server.delayed = False
        server.sample = b"BLENDER" + b"fixture"
        server.redirect = server.corrupt = False
        server.link = f"https://127.0.0.1:{server.server_port}/render_agent.py#{fingerprint(cert)}.{CODE}"
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.fixture
def command(tmp_path):
    script = Path(agent.__file__).resolve()

    def invoke(*args, link="", ok=True):
        p = subprocess.run(
            [sys.executable, "-I", script, *args],
            input=link + "\n",
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env={**os.environ, "HOME": str(tmp_path)},
            cwd=tmp_path,
        )
        assert all(secret not in p.stdout + p.stderr for secret in (CODE, TOKEN))
        assert (p.returncode == 0) == ok, p.stderr
        return [json.loads(line) for line in p.stdout.splitlines()]

    return invoke


def test_pair_no_gpu_and_reuse(tmp_path, farm, command):
    response = command("pair", link=farm.link)
    assert response[0] == {"paired": True}
    assert response[1]["cards"] == {"T4": {"bound": 1, "idle": 1}, "L4": {"bound": 1, "idle": 0}}
    assert response[1]["gpu_job_submitted"] is False
    path = tmp_path / ".render-farm" / "agent.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert CODE not in path.read_text()
    assert farm.calls == [
        ("POST", "/v1/pair", b""),
        ("GET", "/v1/pool", b""),
        ("POST", "/v1/check", agent.PROBE),
    ]
    command("pair", link=farm.link, ok=False)
    assert len(farm.calls) == 3
    command("test")
    assert len(farm.calls) == 5
    farm.corrupt = True
    command("test", ok=False)
    assert not any(url.startswith("/v1/jobs") for _, url, _ in farm.calls)


def test_config_and_jobs(tmp_path, farm, command):
    path = tmp_path / "test" / "isolated.json"
    command("pair", "--config", path, link=farm.link)
    source, dest = tmp_path / "案例.mp4", tmp_path / "output.mp4"
    source.write_bytes(b"sample")
    args = ["--config", path]
    command(*args, "render", source, dest, "--gpu", "T4")
    assert dest.read_bytes() == RESULT
    command(*args, "render", source, dest, ok=False)
    assert farm.calls.count(("POST", "/v1/jobs", b"sample")) == 1
    assert command(*args, "jobs")[0]["jobs"][0]["id"] == JOB
    command(*args, "cancel", JOB)
    assert farm.calls[-1][0] == "DELETE"
    command(*args, "download", JOB, tmp_path / "output2.mp4")
    assert (tmp_path / "output2.mp4").read_bytes() == RESULT
    farm.corrupt = True
    command(*args, "download", JOB, tmp_path / "corrupt.mp4", ok=False)
    assert not (tmp_path / "corrupt.mp4").exists()


def test_denies_bad_pin_and_redirect(tmp_path, farm, command):
    command("pair", link=farm.link.split("#")[0] + "#" + "0" * 64 + "." + CODE, ok=False)
    assert farm.calls == []
    farm.redirect = True
    command("pair", link=farm.link, ok=False)
    assert len(farm.calls) == 1
    assert not (tmp_path / ".render-farm" / "agent.json").exists()


def test_private_addresses_only():
    ast.parse(Path(agent.__file__).read_text(), feature_version=(3, 10))
    for host in ["example.invalid", "8.8.8.8", "user@192.168.1.2", "10.0.0.1/path", "0.0.0.0"]:
        with pytest.raises(SystemExit):
            agent.parse_link(f"https://{host}:8765/render_agent.py#{'f' * 64}.{CODE}")


def test_blender_sample_only_when_explicit(tmp_path, farm, command):
    command("pair", link=farm.link)
    command("test")
    assert not any(url in {"/v1/jobs", "/v1/sample.blend"} for _, url, _ in farm.calls)
    dest = tmp_path / "sample.png"
    farm.sample = (Path(__file__).resolve().parents[1] / "试跑素材" / "样片.blend").read_bytes()
    farm.delayed = True
    result = command("sample", dest, "--gpu", "L4")
    assert [r["status"] for r in result if "status" in r] == ["queued", "succeeded"]
    assert dest.read_bytes() == RESULT
    assert farm.params == [
        {
            "name": "sample.blend",
            "gpu": "L4",
            "kind": "blender",
            "frame": "1",
            "samples": "2",
            "engine": "cycles",
        }
    ]
    assert farm.calls[-4:] == [
        ("GET", "/v1/sample.blend", b""),
        ("POST", "/v1/jobs", farm.sample),
        ("GET", "/v1/jobs/" + JOB, b""),
        ("GET", "/v1/jobs/" + JOB + "/result", b""),
    ]
    command("sample", dest, ok=False)
    assert len(farm.params) == 1


def test_sample_rejects_bad_file_before_submitting(tmp_path, farm, command):
    command("pair", link=farm.link)
    for invalid in (b"", b"Bad scene"):
        farm.sample = invalid
        command("sample", tmp_path / "test.png", ok=False)
    assert not farm.params


def test_blender_query_options(tmp_path, farm, command):
    command("pair", link=farm.link)
    source = tmp_path / "场景.blend"
    source.write_bytes(b"BLENDER-TEST")
    command(
        "render",
        source,
        tmp_path / "frame.png",
        "--gpu",
        "T4",
        "--width",
        "1920",
        "--height",
        "1080",
        "--scale",
        "50",
        "--frame",
        "7",
        "--samples",
        "64",
        "--denoise",
        "--no-transparent",
        "--seed",
        "0",
        "--camera",
        "主机位 & 1",
    )
    assert farm.params[0] == {
        "name": source.name,
        "gpu": "T4",
        "kind": "blender",
        "engine": "cycles",
        "width": "1920",
        "height": "1080",
        "scale": "50",
        "frame": "7",
        "samples": "64",
        "denoise": "true",
        "transparent": "false",
        "seed": "0",
        "camera": "主机位 & 1",
    }
    for engine in ("eevee", "workbench"):
        command("render", source, tmp_path / (engine + ".png"), "--engine", engine)
        assert farm.params[-1] == {
            "name": source.name,
            "gpu": "auto",
            "kind": "blender",
            "engine": engine,
            "frame": "1",
            "samples": "32",
        }
    command("render", source, tmp_path / "alpha.png", "--no-denoise", "--transparent")
    assert farm.params[-1]["denoise"] == "false" and farm.params[-1]["transparent"] == "true"
    n = len(farm.calls)
    for args in [
        ("--width", "1"),
        ("--width", "16", "--height", "8193"),
        ("--height", "16"),
        ("--engine", "bad"),
        ("--engine", "eevee", "--denoise"),
        ("--engine", "eevee", "--no-denoise"),
        ("--engine", "workbench", "--seed", "0"),
        ("--engine", "workbench", "--samples", "2"),
        ("--seed", "2147483648"),
        ("--scale", "0"),
        ("--scale", "201"),
        ("--camera", "   "),
        ("--camera", "a" * 129),
    ]:
        command("render", source, tmp_path / "bad.png", *args, ok=False)
    assert len(farm.calls) == n


def test_sample_without_matching_gpu(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    client = Mock()
    client.api.return_value = {"nodes": [{"gpu": "T4", "busy": False}]}
    with pytest.raises(SystemExit, match="尚未接入"):
        agent.sample(client, SimpleNamespace(dest=tmp_path / "sample.png", gpu="L4"))
    client.api.assert_called_once_with("GET", "/v1/pool")
    client.request.assert_not_called()
