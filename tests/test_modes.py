import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from farm import worker
from farm.__main__ import allowed_host
from farm.api import create_app
from farm.store import Queue


def test_allowed_host_policy():
    assert not allowed_host("0.0.0.0")
    assert not allowed_host("8.8.8.8")
    assert allowed_host("10.1.2.3")
    assert allowed_host("127.0.0.1")


def test_private_server_loopback_and_coordinator_only_scheduling(tmp_path):
    app = create_app(tmp_path, mode="mine")
    q = app.state.queue
    h = {"Authorization": "Bearer " + q.key("local", "member")}
    with TestClient(app, base_url="http://127.0.0.1:10001", client=("127.0.0.1", 50211)) as c:
        assert c.get("/v1/pool", headers=h).status_code == 200
        for extra in [{"Host": "others.invalid"}, {"X-Forwarded-For": "10.0.0.2"}]:
            assert c.get("/v1/pool", headers=h | extra).status_code == 403
        assert c.post("/internal/claim", headers=h).status_code == 403
        headers = h | {"Content-Type": "application/octet-stream"}
        # Callers cannot select CPU or pin a GPU/node in mine mode.
        assert (
            c.post(
                "/v1/jobs",
                params={"kind": "ffmpeg", "name": "中文.mov", "gpu": "CPU"},
                headers=headers,
                content=b"file",
            ).status_code
            == 422
        )
        assert (
            c.post(
                "/v1/jobs",
                params={"kind": "ffmpeg", "name": "中文.mov", "gpu": "LOCAL"},
                headers=headers,
                content=b"file",
            ).status_code
            == 422
        )
        response = c.post(
            "/v1/jobs",
            params={"kind": "ffmpeg", "name": "中文.mov"},
            headers=headers,
            content=b"file",
        )
        assert response.status_code == 202
        assert response.json()["gpu"] == "auto"
        assert q.claim("cpu-only", "CPU", ["ffmpeg"]) is None
        item = q.claim("win-1", "LOCAL", ["ffmpeg"])
        assert item["id"] == response.json()["id"]
        out = tmp_path / "rendered.part"
        out.write_bytes(b"rendered")
        q.finish("win-1", item["id"], item["lease"], part=out)
        assert c.get("/v1/jobs/" + item["id"] + "/result", headers=h).content == b"rendered"
    with TestClient(app, base_url="http://127.0.0.1", client=("192.168.1.14", 60000)) as remote:
        assert remote.get("/v1/pool", headers=h).status_code == 403


def test_failed_key_rotation_keeps_old_auth(tmp_path):
    q = Queue(tmp_path)
    key = tmp_path / "first.key"
    old = q.key("member", "member", out=key)
    assert os.stat(key).st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        q.key("member", "member", rotate=True, out=key)
    assert q.auth(old, "member") == "member"


def test_gpu_only_in_isolated_container(tmp_path):
    a = SimpleNamespace(demo=False, native=False, gpu="LOCAL", device=1)
    task = worker.command(a, "blender", tmp_path, {"options": {"frame": 2}}, "test-render")
    assert task[:2] == ["docker", "run"]
    assert "--network=none" in task
    assert "--read-only" in task
    assert "--cap-drop=ALL" in task
    assert task[task.index("--gpus") + 1] == "device=1"
    assert f"{tmp_path}/in:/data/in:ro" in task
    assert "LOCAL" in task and "CPU" not in task
    assert "--check" in worker.command(a, "blender")
