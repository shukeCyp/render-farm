import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from farm import mine, worker
from farm.__main__ import allowed_host
from farm.api import create_app
from farm.store import Queue


def test_private_alias_and_card_policy(tmp_path):
    assert mine.spool(tmp_path, "one") != mine.spool(tmp_path, "two")
    for bad in ["default", "best", "AUTO", "../work", "@alias"]:
        with pytest.raises(ValueError):
            mine.spool(tmp_path, bad)
    assert mine.slots(["T4:low", "L4:hi"]) == {"low": "T4", "hi": "L4"}
    for bad in [["T4:desk", "L4:desk"], ["L4:../../../"], ["GPU:abc"]]:
        with pytest.raises(ValueError):
            mine.slots(bad)
    assert not allowed_host("0.0.0.0")
    assert not allowed_host("8.8.8.8")
    assert allowed_host("10.1.2.3")
    assert allowed_host("127.0.0.1")


def test_private_server_loopback_and_static_slot(tmp_path):
    app = create_app(tmp_path, mode="mine")
    q = app.state.queue
    h = {"Authorization": "Bearer " + q.key("local", "member")}
    with TestClient(app, base_url="http://127.0.0.1:10001", client=("127.0.0.1", 50211)) as c:
        assert c.get("/v1/pool", headers=h).status_code == 200
        for extra in [{"Host": "others.invalid"}, {"X-Forwarded-For": "10.0.0.2"}]:
            assert c.get("/v1/pool", headers=h | extra).status_code == 403
        assert c.post("/internal/claim", headers=h).status_code == 403
        headers = h | {"Content-Type": "application/octet-stream"}
        params = {"kind": "ffmpeg", "name": "中文.mov", "gpu": "CPU"}
        assert c.post("/v1/jobs", params=params, headers=headers, content=b"file").status_code == 422
        params["gpu"] = "L4"
        response = c.post("/v1/jobs", params=params, headers=headers, content=b"file")
        assert response.status_code == 202
        assert q.claim("tiny", "T4", ["ffmpeg"]) is None
        item = q.claim("desk", "L4", ["ffmpeg"])

        def simulate(argv, **kwargs):
            assert argv[3:10] == ["farm.personal", "--account", "owner", "--session", "desk", "--gpu", "L4"]
            assert Path(argv[-2]).read_bytes() == b"file"
            Path(argv[-1]).write_bytes(b"rendered")
            return SimpleNamespace(poll=lambda: 0, returncode=0)

        with patch.object(subprocess, "Popen", side_effect=simulate):
            mine.transfer(q, "owner", "desk", "L4", item)
        assert c.get("/v1/jobs/" + item["id"] + "/result", headers=h).content == b"rendered"
    with TestClient(app, base_url="http://127.0.0.1", client=("192.168.1.14", 60000)) as remote:
        assert remote.get("/v1/pool", headers=h).status_code == 403


def test_private_spool_no_repeat_after_interruption(tmp_path):
    q = Queue(tmp_path)
    temp = tmp_path / "upload"
    temp.write_bytes(b"source")
    q.submit("local", "my.blend", "blender", "L4", {"samples": 2}, temp)
    q.claim("desk", "L4", ["blender"])
    with q.db() as db:
        db.execute("UPDATE jobs SET expires=0")
    retry = q.claim("desk", "L4", ["blender"])
    with patch.object(subprocess, "Popen") as popen, pytest.raises(ValueError, match="重复消耗"):
        mine.transfer(q, "owner", "desk", "L4", retry)
    popen.assert_not_called()


def test_failed_key_rotation_keeps_old_auth(tmp_path):
    q = Queue(tmp_path)
    key = tmp_path / "first.key"
    old = q.key("member", "member", out=key)
    assert os.stat(key).st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        q.key("member", "member", rotate=True, out=key)
    assert q.auth(old, "member") == "member"


def test_gpu_only_in_isolated_container(tmp_path):
    a = SimpleNamespace(demo=False, gpu="T4", device=1)
    task = worker.command(a, "blender", tmp_path, {"options": {"frame": 2}}, "test-render")
    assert task[:2] == ["docker", "run"]
    assert "--network=none" in task
    assert "--read-only" in task
    assert "--cap-drop=ALL" in task
    assert task[task.index("--gpus") + 1] == "device=1"
    assert f"{tmp_path}/in:/data/in:ro" in task
    assert "T4" in task and "CPU" not in task
    assert "--check" in worker.command(a, "blender")
