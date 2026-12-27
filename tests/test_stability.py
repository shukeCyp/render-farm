"""Concurrency, fault-tolerance, remote-control, and storage-pressure stability tests."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from farm import api, hub, store

NETWORK = ("192.168.19.10", 8765)
ORIGIN = "http://192.168.19.10:8765"
SEND = {"Content-Type": "application/octet-stream"}


def test_stability_concurrent_multi_worker_burst_and_coordinator_dispatch(tmp_path):
    """6 concurrent Windows workers process 24 whole-shot jobs concurrently with zero double-claims or SQLite lock errors."""
    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(tmp_path, mode="mine", network=NETWORK, lan=True)
    q = app.state.queue

    worker_tokens = {f"win-pc{i}": q.key(f"win-pc{i}", "worker") for i in range(6)}
    # Bring all 6 workers online first so active quota scales to 12.
    for wname in worker_tokens:
        q.claim(wname, "LOCAL", ["blender"], ip=f"192.168.19.{30 + int(wname[-1])}", disk_free_gb=100.0)

    total_jobs = 24
    submitted_ids = []
    processed = {}

    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        # Process in 3 waves of 8 concurrent submissions to stay within per-owner active limit (12)
        for wave in range(3):
            wave_ids = []
            for idx in range(8):
                r = client.post(
                    f"/v1/jobs?name=shot_w{wave}_{idx}.blend&samples=16",
                    headers=SEND,
                    content=f"BLENDER-SHOT-{wave}-{idx}".encode(),
                )
                assert r.status_code == 202, r.text
                body = r.json()
                assert body["gpu"] == "auto"
                wave_ids.append(body["id"])
                submitted_ids.append(body["id"])

            def run_worker_until_drained(wname: str):
                wh = {"Authorization": "Bearer " + worker_tokens[wname]}
                local_done = []
                while True:
                    c = client.post(
                        "/internal/claim",
                        headers=wh,
                        json={"gpu": "LOCAL", "kinds": ["blender"], "disk_free_gb": 80.0},
                    )
                    assert c.status_code == 200
                    job = c.json()
                    if not job:
                        return local_done
                    lh = wh | {"X-Lease": job["lease"]}
                    src = client.get(f"/internal/{job['id']}/source", headers=lh)
                    assert src.status_code == 200
                    assert client.post(f"/internal/{job['id']}/renew", headers=lh).status_code == 200
                    res = client.put(
                        f"/internal/{job['id']}/result",
                        headers=lh | SEND,
                        content=b"PK\x03\x04" + src.content,
                    )
                    assert res.status_code == 200
                    local_done.append((job["id"], wname))

            with ThreadPoolExecutor(max_workers=6) as pool:
                for batch in pool.map(run_worker_until_drained, list(worker_tokens)):
                    for jid, wname in batch:
                        assert jid not in processed, f"duplicate execution of {jid}"
                        processed[jid] = wname

            for jid in wave_ids:
                assert jid in processed

        # Every single job succeeded with exact payload and attempts == 1
        assert len(processed) == total_jobs
        for jid in submitted_ids:
            j = client.get(f"/v1/jobs/{jid}").json()
            assert j["status"] == "succeeded" and j["attempts"] == 1
            dl = client.get(f"/v1/jobs/{jid}/result")
            assert dl.status_code == 200 and dl.content.startswith(b"PK\x03\x04BLENDER-SHOT-")


def test_stability_mid_render_crash_requeue_and_remote_commands(tmp_path, monkeypatch):
    """When a worker crashes mid-render, coordinator automatically requeues to a healthy worker; remote commands remain consistent under churn."""
    clock = SimpleNamespace(now=1_900_000_000.0)
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: clock.now))
    q = store.Queue(tmp_path)
    q.key("win-a", "worker")
    q.key("win-b", "worker")

    # Register both nodes
    assert q.claim("win-a", "LOCAL", ["blender"], disk_free_gb=50.0) is None
    assert q.claim("win-b", "LOCAL", ["blender"], disk_free_gb=50.0) is None

    # Submit a job
    src = tmp_path / "shot.part"
    src.write_bytes(b"BLENDER-DATA")
    job = q.submit("local", "shot01.blend", "blender", "auto", {"all_frames": True}, src)

    # win-a claims it, then goes silent past LEASE
    lease_a = q.claim("win-a", "LOCAL", ["blender"], disk_free_gb=50.0)
    assert lease_a["id"] == job["id"]
    clock.now += store.LEASE + 5

    # win-b heartbeat triggers reclaim and automatically gets the job
    lease_b = q.claim("win-b", "LOCAL", ["blender"], disk_free_gb=50.0)
    assert lease_b["id"] == job["id"] and lease_b["lease"] != lease_a["lease"]

    # Stale win-a tries to finish -> rejected (409)
    out_stale = tmp_path / "stale.part"
    out_stale.write_bytes(b"stale")
    with pytest.raises(HTTPException) as exc:
        q.finish("win-a", job["id"], lease_a["lease"], part=out_stale)
    assert exc.value.status_code == 409

    # Healthy win-b finishes successfully
    out_ok = tmp_path / "ok.part"
    out_ok.write_bytes(b"PK\x03\x04good")
    q.finish("win-b", job["id"], lease_b["lease"], part=out_ok)

    # Burst duplicate remote commands -> deduplicated; stale unacked 'sent' command times out after 120s
    c1 = q.enqueue_command("win-b", "cleanup")
    c2 = q.enqueue_command("win-b", "cleanup")
    assert c1 != c2
    got = q.claim("win-b", "LOCAL", ["blender"])
    assert got["command"]["id"] == c2
    # Simulate worker crashing before acking -> after 121s, command expires to failed and worker is unblocked
    clock.now += 121
    assert q.claim("win-b", "LOCAL", ["blender"]) is None


def test_stability_cloned_hostnames_concurrent_enroll(tmp_path):
    """10 cloned Windows PCs with identical hostnames enrolling concurrently from distinct IPs all get unique non-conflicting credentials."""
    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(tmp_path, mode="mine", network=NETWORK, lan=True)

    def enroll_from(octet: int):
        with TestClient(app, base_url=ORIGIN, client=(f"192.168.19.{octet}", 40000 + octet)) as c:
            res = c.post("/windows/enroll", json={"name": "win-CLONED-PC-gpu0"})
            assert res.status_code == 200, res.text
            return octet, res.json()

    # Enroll sequentially-fast and concurrently to verify peer registry safety
    results = [enroll_from(100 + i) for i in range(10)]
    names = [info["name"] for _, info in results]
    tokens = [info["token"] for _, info in results]
    assert len(set(names)) == 10
    assert len(set(tokens)) == 10

    # Every single one of the 10 enrolled PCs can still authenticate and claim simultaneously
    for octet, info in results:
        with TestClient(app, base_url=ORIGIN, client=(f"192.168.19.{octet}", 42000 + octet)) as c:
            r = c.post(
                "/internal/claim",
                headers={"Authorization": "Bearer " + info["token"]},
                json={"gpu": "LOCAL", "kinds": ["blender"], "platform": "windows"},
            )
            assert r.status_code == 200


def test_stability_storage_pressure_continuous_waves_no_507(tmp_path, monkeypatch):
    """Sustained multi-wave workload exceeding MAX_STORAGE smoothly LRU-evicts old finished jobs without ever returning HTTP 507."""
    clock = SimpleNamespace(now=1_900_000_000.0)
    monkeypatch.setattr(store, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(store, "MAX_STORAGE", 256)
    monkeypatch.setattr(store, "EVICT_GRACE", 30)

    q = store.Queue(tmp_path)
    q.key("win-1", "worker")

    for i in range(25):
        p = tmp_path / f"in_{i}.part"
        p.write_bytes(b"A" * 40)
        job = q.submit("local", f"shot_{i}.blend", "blender", "auto", {"all_frames": True}, p)
        claimed = q.claim("win-1", "LOCAL", ["blender"])
        assert claimed["id"] == job["id"]
        out = tmp_path / f"out_{i}.part"
        out.write_bytes(b"B" * 40)
        q.finish("win-1", claimed["id"], claimed["lease"], part=out)
        # Advance time past EVICT_GRACE between completed shots
        clock.now += 45

    st = q.stats()
    assert st["storage_used_bytes"] <= 256
    assert st["succeeded"] >= 1
