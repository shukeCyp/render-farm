"""Offline API tests. No renderer, user account or network listener is required."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from farm import store
from farm.api import create_app

BINARY = {"Content-Type": "application/octet-stream"}


@pytest.fixture
def api(tmp_path):
    with TestClient(create_app(tmp_path, mode="team")) as client:
        q = client.app.state.queue
        headers = {
            name: {"Authorization": "Bearer " + q.key(name, role)}
            for name, role in (("alice", "member"), ("bob", "member"), ("w1", "worker"), ("w2", "worker"))
        }
        yield client, q, headers


@pytest.fixture
def clock(monkeypatch):
    # Replace the module binding only. Leave the test client and event loop clocks alone.
    value = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: value.now))
    return value


def submit(api, *, who="alice", expected=202, **params):
    client, _, headers = api
    response = client.post(
        "/v1/jobs",
        headers=headers[who] | BINARY,
        content=b"source",
        params={"name": "片段.mov", "kind": "ffmpeg", **params},
    )
    assert response.status_code == expected, response.text
    return response.json()


def claim(api, who="w1", gpu="LOCAL", kinds=("ffmpeg",)):
    client, _, headers = api
    response = client.post("/internal/claim", json={"gpu": gpu, "kinds": kinds}, headers=headers[who])
    assert response.status_code == 200, response.text
    return response.json()


def lease(api, assignment, worker="w1"):
    return api[2][worker] | {"X-Lease": assignment["lease"]}


def finish(api, assignment, worker="w1", result=b"rendered"):
    return api[0].put(
        f"/internal/{assignment['id']}/result",
        headers=lease(api, assignment, worker) | BINARY,
        content=result,
    )


def test_documentation_and_roles(api):
    client, _, h = api
    assert client.get("/healthz").json() == {"ok": True, "mode": "team"}
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/v1/jobs" in schema["paths"]
    assert not any(path.startswith("/internal") for path in schema["paths"])
    assert client.get("/v1/jobs").status_code == 401
    assert client.get("/v1/pool", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v1/jobs", headers=h["w1"]).status_code == 403
    invalid = client.post("/internal/claim", headers=h["bob"], json={"gpu": "LOCAL", "kinds": ["ffmpeg"]})
    assert invalid.status_code == 403
    submit(api, who="w1", expected=403)


def test_lifecycle_and_owner_isolation(api):
    client, _, h = api
    req = submit(api, height=720)
    job = req["id"]
    url = f"/v1/jobs/{job}"
    assert req["status"] == "queued" and req["input_bytes"] == 6
    assert client.get(url + "/result", headers=h["alice"]).status_code == 409
    assert client.get("/v1/jobs", headers=h["bob"]).json() == []
    assert client.get(url, headers=h["bob"]).status_code == 404
    assert client.delete(url, headers=h["bob"]).status_code == 404
    item = claim(api, gpu="LOCAL")
    assert item["id"] == job and item["options"] == {"height": 720}
    assert "owner" not in item and "name" not in item
    running = client.get(url, headers=h["alice"]).json()
    assert running["status"] == "running" and running["assigned_gpu"] == "LOCAL"
    assert not {"worker", "lease", "owner"}.intersection(running.keys())
    node = client.get("/v1/pool", headers=h["bob"]).json()["nodes"][0]
    assert node == {"gpu": "LOCAL", "kinds": ["ffmpeg"], "busy": True}
    source = f"/internal/{job}/source"
    assert client.get(source, headers=lease(api, item)).content == b"source"
    assert client.get(source, headers=lease(api, item, "w2")).status_code == 409
    assert client.get(source, headers=lease(api, item, "alice")).status_code == 403
    assert client.get(source, headers=h["w1"] | {"X-Lease": "0" * 48}).status_code == 409
    assert finish(api, item, "w2").status_code == 409
    assert finish(api, item).status_code == 200
    assert finish(api, item, result=b"duplicate").status_code == 409
    assert client.get(url + "/result", headers=h["bob"]).status_code == 404
    assert client.get(url + "/result", headers=h["alice"]).content == b"rendered"
    final = client.get("/v1/jobs", headers=h["alice"]).json()[0]
    assert final["status"] == "succeeded" and final["result_bytes"] == 8
    assert client.delete(url, headers=h["alice"]).status_code == 409


def test_matching_and_busy_worker(api):
    client, _, h = api
    a = submit(api, gpu="LOCAL", kind="blender", name="场景.blend", frame=4)
    b = submit(api, gpu="CPU")
    c = submit(api)
    assert claim(api, gpu="CPU", kinds=["blender"]) is None
    picked = claim(api, gpu="LOCAL")
    assert picked["id"] == c["id"]
    assert claim(api, gpu="LOCAL", kinds=["blender"]) is None
    assert claim(api, who="w2", gpu="CPU")["id"] == b["id"]
    assert finish(api, picked).status_code == 200
    scene = claim(api, gpu="LOCAL", kinds=["blender"])
    assert scene["id"] == a["id"] and scene["options"] == {"frame": 4, "samples": 32}
    assert finish(api, scene).status_code == 200
    response = client.get(f"/v1/jobs/{scene['id']}/result", headers=h["alice"])
    assert ".png" in response.headers["content-disposition"]


def test_atomic_concurrent_claim(api):
    job = submit(api)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda who: claim(api, who), ["w1", "w2"]))
    assert [x["id"] for x in claims if x] == [job["id"]]
    client, _, h = api
    assert client.get("/v1/jobs", headers=h["alice"]).json()[0]["attempts"] == 1


def test_renew_reclaim_and_reject_stale_results(api, clock):
    client, q, h = api
    job = submit(api)["id"]
    original = claim(api)
    url = f"/internal/{job}/renew"
    clock.now += store.LEASE - 1
    assert client.post(url, headers=lease(api, original)).status_code == 200
    clock.now += 2
    assert claim(api, "w2") is None
    clock.now += store.LEASE
    assert client.post(url, headers=lease(api, original)).status_code == 409
    assert finish(api, original).status_code == 409
    q.maintain()
    assert client.get("/v1/pool", headers=h["alice"]).json()["nodes"] == []
    # Even the exact same worker cannot use the previous lease after reassignment.
    retry = claim(api)
    assert original["id"] == retry["id"] == job and original["lease"] != retry["lease"]
    assert finish(api, original).status_code == 409
    assert finish(api, retry, result=b"retry").status_code == 200
    assert client.get(f"/v1/jobs/{job}/result", headers=h["alice"]).content == b"retry"


def test_retry_limit_on_lost_workers(api, clock):
    client, q, h = api
    job = submit(api)["id"]
    for _ in range(store.MAX_TRIES):
        assert claim(api)["id"] == job
        clock.now += store.LEASE + 1
    q.maintain()
    assert claim(api) is None
    final = client.get(f"/v1/jobs/{job}", headers=h["alice"]).json()
    assert final["status"] == "failed" and final["attempts"] == store.MAX_TRIES and final["error"]


def test_cancel_and_failure(api):
    client, _, h = api
    job = submit(api)["id"]
    first = claim(api)
    assert client.delete(f"/v1/jobs/{job}", headers=h["alice"]).json()["status"] == "cancelled"
    assert finish(api, first).status_code == 409
    other = submit(api)["id"]
    second = claim(api)
    response = client.post(f"/internal/{other}/fail?code=timeout", headers=lease(api, second))
    assert response.status_code == 200
    failed = client.get(f"/v1/jobs/{other}", headers=h["alice"]).json()
    assert failed["status"] == "failed" and failed["error"] and failed["has_log"] is False
    assert client.get(f"/v1/jobs/{other}/result", headers=h["alice"]).status_code == 409
    empty_log = client.get(f"/v1/jobs/{other}/log", headers=h["alice"]).json()
    assert empty_log["log"] == "" and empty_log["has_log"] is False

    third = submit(api)["id"]
    claimed = claim(api)
    secret_log = "[渲染失败] RuntimeError: CUDA out of memory token=rf_SecretToken123456"
    fail_with_log = client.post(
        f"/internal/{third}/fail?code=render",
        headers=lease(api, claimed),
        json={
            "summary": "渲染失败：GPU 显存不足 (CUDA Out of Memory) rf_SecretToken123456",
            "log": secret_log,
        },
    )
    assert fail_with_log.status_code == 200
    detail = client.get(f"/v1/jobs/{third}", headers=h["alice"]).json()
    assert detail["status"] == "failed" and detail["has_log"] is True
    assert "GPU 显存不足" in detail["error"] and "rf_SecretToken123456" not in detail["error"]
    log_resp = client.get(f"/v1/jobs/{third}/log", headers=h["alice"])
    assert log_resp.status_code == 200
    log_data = log_resp.json()
    assert "CUDA out of memory" in log_data["log"]
    assert "rf_SecretToken123456" not in log_data["log"]
    assert "rf_***" in log_data["log"]
    assert log_data["worker"] == "w1"
    assert client.get(f"/v1/jobs/{third}/log", headers=h["bob"]).status_code == 404


def test_worker_failure_diagnostics():
    from types import SimpleNamespace

    from farm import worker

    summary, advice = worker._diagnose_failure(
        "render",
        1,
        "[FARM] Detected 2 unpacked external resource(s):\n"
        "[FARM]   - UNPACKED: D:\\proj\\tex\\water.exr\n"
        "RuntimeError: Use File > External Data > Pack Resources before submitting (未打包外部资源 2 个: water.exr, smoke.vdb)",
    )
    assert "未打包" in summary and "2" in summary and "Pack Resources" in advice

    summary2, _ = worker._diagnose_failure("render", 0xC0000005, "EXCEPTION_ACCESS_VIOLATION")
    assert "崩溃" in summary2 or "访问冲突" in summary2

    args = SimpleNamespace(gpu="CPU", device=0, native=True, demo=False, label="test-node")
    job = {"id": "a" * 32, "kind": "blender", "input_bytes": 1024 * 1024, "options": {"samples": 32}}
    s, rep = worker._build_failure_report(
        outcome="render",
        returncode=1,
        elapsed=14.2,
        raw_log="[FARM] Rendering frame 42 (1/100)\nRuntimeError: CUDA_ERROR_OUT_OF_MEMORY\n",
        args=args,
        job=job,
        node_ctx={"label": "win-4060", "platform": "windows", "blender": "Blender 5.2.4 LTS"},
    )
    assert "显存不足" in s
    assert "1. 失败诊断摘要" in rep
    assert "2. 节点与硬件快照" in rep
    assert "4. 关键错误与阶段提取" in rep
    assert "5. 完整渲染输出" in rep
    assert "Rendering frame 42" in rep


def test_stop_partial_flow_and_png_packing(api, tmp_path):
    import zipfile

    from farm import render as renderer

    client, _, h = api
    # Single-frame or ffmpeg jobs reject stop-partial
    ff_job = submit(api)["id"]
    ff_claimed = claim(api)
    assert client.post(f"/v1/jobs/{ff_job}/stop-partial", headers=h["alice"]).status_code == 409
    assert finish(api, ff_claimed).status_code == 200

    # Blender sequence job supports stop-partial -> renew notifies worker -> result saves note
    seq = client.post(
        "/v1/jobs?kind=blender&name=shot.blend&gpu=LOCAL&frame=1&frame_end=10&samples=16",
        content=b"blend-data",
        headers=h["alice"] | BINARY,
    )
    assert seq.status_code == 202
    jid = seq.json()["id"]
    # Queued job cannot stop-partial yet
    assert client.post(f"/v1/jobs/{jid}/stop-partial", headers=h["alice"]).status_code == 409
    claimed = claim(api, kinds=["blender"])
    assert claimed["id"] == jid
    renew_before = client.post(f"/internal/{jid}/renew", headers=lease(api, claimed))
    assert renew_before.status_code == 200 and renew_before.json()["stop_partial"] is False

    stop_res = client.post(f"/v1/jobs/{jid}/stop-partial", headers=h["alice"])
    assert stop_res.status_code == 200 and stop_res.json()["stop_partial"] is True
    renew_after = client.post(f"/internal/{jid}/renew", headers=lease(api, claimed))
    assert renew_after.status_code == 200 and renew_after.json()["stop_partial"] is True

    note = "已提前收尾，返回 2 帧（第 1–2 帧）"
    put_res = client.put(
        f"/internal/{jid}/result",
        params={"note": note},
        content=b"PK\x05\x06" + b"\x00" * 18,
        headers=lease(api, claimed) | BINARY,
    )
    assert put_res.status_code == 200
    done = client.get(f"/v1/jobs/{jid}", headers=h["alice"]).json()
    assert done["status"] == "succeeded" and done["stop_partial"] is False and done["note"] == note

    # Partial PNG packing includes only valid complete PNGs and skips half-written files
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    valid_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20 + b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
    (frames_dir / "0001.png").write_bytes(valid_png)
    (frames_dir / "0002.png").write_bytes(valid_png)
    (frames_dir / "0003.png").write_bytes(b"\x89PNG\r\n\x1a\npartial-corrupt")
    out_zip = tmp_path / "partial.zip"
    meta = renderer.pack_partial_frames(frames_dir, out_zip)
    assert meta == {"count": 2, "first": 1, "last": 2}
    with zipfile.ZipFile(out_zip) as zf:
        assert sorted(zf.namelist()) == ["0001.png", "0002.png"]


def test_retention_cleanup_and_restart(api, clock):
    client, q, h = api
    job = submit(api)["id"]
    assert finish(api, claim(api)).status_code == 200
    pending = submit(api)["id"]
    orphan = q.files / "orphan.out"
    partial = q.files / "upload.part"
    for path in (orphan, partial):
        path.write_bytes(b"x")
    clock.now += store.RETENTION - 1
    q.maintain()
    assert not orphan.exists() and partial.exists()
    assert client.get(f"/v1/jobs/{job}/result", headers=h["alice"]).content == b"rendered"
    clock.now += 2
    q.maintain()
    assert client.get(f"/v1/jobs/{job}", headers=h["alice"]).status_code == 404
    assert not (q.files / f"{job}.src").exists() and not (q.files / f"{job}.out").exists()
    restarted = store.Queue(q.path)
    restarted.maintain(startup=True)
    assert not partial.exists()
    assert (q.files / f"{pending}.src").read_bytes() == b"source"
    assert restarted.claim("w2", "LOCAL", ["ffmpeg"])["id"] == pending


def test_user_quota_revoke_and_rotation(api):
    client, q, h = api
    for _ in range(store.MAX_ACTIVE):
        submit(api)
    item = claim(api)
    submit(api, expected=429)
    submit(api, who="bob")
    assert finish(api, item).status_code == 200
    submit(api)
    q.revoke("alice")
    assert client.get("/v1/jobs", headers=h["alice"]).status_code == 401
    replacement = {"Authorization": "Bearer " + q.key("alice", "member", rotate=True)}
    assert client.get("/v1/jobs", headers=h["alice"]).status_code == 401
    jobs = client.get("/v1/jobs", headers=replacement).json()
    assert sum(j["status"] == "cancelled" for j in jobs) == store.MAX_ACTIVE
    assert client.get("/v1/pool", headers=h["bob"]).json()["queue"] == 1


def test_queue_storage_limit(api, monkeypatch):
    monkeypatch.setattr(store, "MAX_STORAGE", 8)
    job = submit(api)
    submit(api, expected=507)
    item = claim(api)
    assert item["id"] == job["id"]
    assert finish(api, item).status_code == 507
    assert finish(api, item, result=b"ok").status_code == 200


@pytest.mark.parametrize(
    "params",
    [
        {"name": "../clip.mp4"},
        {"name": "clip.m3u8"},
        {"gpu": "TPU"},
        {"height": 721},
        {"kind": "blender", "name": "scene.blend", "samples": 0},
        {"kind": "shell"},
    ],
)
def test_invalid_parameters(api, params):
    submit(api, expected=422, **params)
    assert not list(api[1].files.iterdir())


@pytest.mark.parametrize(
    ("metadata", "status"),
    [
        ({"Content-Type": "text/plain"}, 415),
        ({"Content-Length": str(store.MAX_INPUT_BYTES + 1)}, 413),
        ({"Content-Length": "7"}, 400),
        ({"Content-Length": "5"}, 413),
    ],
)
def test_invalid_upload(api, metadata, status):
    client, q, h = api
    response = client.post(
        "/v1/jobs?name=test.mp4&kind=ffmpeg", content=b"source", headers=h["alice"] | BINARY | metadata
    )
    assert response.status_code == status
    assert not list(q.files.iterdir())
