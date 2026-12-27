"""Offline tests for the pure-LAN Windows Desktop master controller (no Colab, no GUI window)."""

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

from farm import hub, lifetime, manager


def test_desktop_lifecycle_remote_control_and_exe_fetch(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "detect", lambda: "192.168.10.132")
    desktop = manager.Desktop(tmp_path)

    st = desktop.state()
    assert st["workers"] == []
    assert st["exe"]["available"] is False
    assert st["setup_url"] == "http://192.168.10.132:8765/windows"
    assert st["running"] is False

    # Add, rotate, remove workers
    w1 = desktop.add_worker("win-4060-a")
    w2 = desktop.add_worker("win-4060-b")
    assert w1["ok"] and w2["ok"]
    assert w1["command"].startswith("render-node.exe --url ")
    assert w1["token"] not in json.dumps(desktop.state())

    # Bring both workers online via Queue.claim
    desktop._q.claim(
        "win-4060-a",
        "LOCAL",
        ["blender"],
        label="PC-A · RTX 4060",
        ip="192.168.10.36",
        blender="Blender 5.2.4",
        disk_free_gb=120.5,
        version="0.3.0",
        uptime_sec=600.0,
    )
    desktop._q.claim(
        "win-4060-b",
        "LOCAL",
        ["blender"],
        label="PC-B · RTX 4060",
        ip="192.168.10.39",
        blender="Blender 5.2.4",
        disk_free_gb=88.0,
        version="0.3.0",
        uptime_sec=1200.0,
    )
    workers = desktop.state()["workers"]
    assert len(workers) == 2
    assert all(w["online"] and w["blender"] == "Blender 5.2.4" for w in workers)
    assert workers[0]["ip"] == "192.168.10.36"

    # Update command blocked until render-node.exe is cached
    assert not desktop.control_worker("win-4060-a", "update")["ok"]
    assert not desktop.control_all_workers("update")["ok"]
    assert not desktop.control_worker("win-4060-a", "invalid_cmd")["ok"]

    # Remote control single & batch
    assert desktop.control_worker("win-4060-a", "pause")["ok"]
    cmd = desktop._q.claim("win-4060-a", "LOCAL", ["blender"])
    assert cmd["command"]["action"] == "pause"
    desktop._q.ack_command("win-4060-a", cmd["command"]["id"], ok=True, message="已暂停接单")
    assert desktop.state()["workers"][0]["paused"] is True

    assert desktop.control_all_workers("cleanup")["ok"]
    for name in ("win-4060-a", "win-4060-b"):
        c = desktop._q.claim(name, "LOCAL", ["blender"])
        assert c["command"]["action"] == "cleanup"
        desktop._q.ack_command(name, c["command"]["id"], ok=True, message="已清理 3 项")

    # Fetch Windows EXE from a local test HTTP server (both invalid non-MZ and valid MZ)
    fake_exe = b"MZ" + b"\x00" * 4096

    class ExeHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            payload = fake_exe if self.path == "/good.exe" else b"not-an-exe-html"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), ExeHandler) as srv:
        t = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
        t.start()
        try:
            bad = desktop.fetch_windows_exe(url=f"http://127.0.0.1:{srv.server_port}/bad.exe")
            assert not bad["ok"]
            assert desktop.state()["exe"]["available"] is False

            good = desktop.fetch_windows_exe(url=f"http://127.0.0.1:{srv.server_port}/good.exe")
            assert good["ok"]
            exe_st = desktop.state()["exe"]
            assert exe_st["available"] is True and exe_st["size"] == len(fake_exe) and exe_st["sha256"]
        finally:
            srv.shutdown()
            t.join(timeout=2)

    # Now remote update succeeds for all online workers
    assert desktop.control_all_workers("update")["ok"]
    for name in ("win-4060-a", "win-4060-b"):
        c = desktop._q.claim(name, "LOCAL", ["blender"])
        assert c["command"]["action"] == "update"

    # Closing blocks new operations cleanly
    desktop._close()
    assert not desktop.control_worker("win-4060-a", "resume")["ok"]


def test_desktop_lifetime_resume_and_shutdown(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "detect", lambda: "192.168.10.132")
    state_dir = tmp_path / "desktop"
    state_dir.mkdir(parents=True)
    active = {"nonce": "abc123", "host": "192.168.10.132", "port": 8765}
    with patch.object(lifetime, "runtime", return_value=active):
        desktop = manager.Desktop(tmp_path)
        assert desktop._running() is True
        assert desktop.state()["url"] == "http://192.168.10.132:8765"
        assert "http://192.168.10.132:8765/v1/jobs" in desktop.state()["agent"]

    with patch.object(lifetime, "runtime", side_effect=[active, None]):
        res = desktop.shutdown()
        assert res["ok"]
        assert json.loads((state_dir / "stop.json").read_text()) == "abc123"


def test_desktop_windows_reports_and_browser_open(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "detect", lambda: "192.168.10.132")
    desktop = manager.Desktop(tmp_path)
    reports_path = desktop._q.path / "windows-reports.json"
    lifetime.write_private(
        reports_path,
        [{"id": "r1", "hostname": "PC-1", "step": "检测显卡", "message": "驱动异常", "ts": time.time()}],
    )
    st = desktop.state()
    assert len(st["windows_reports"]) == 1
    assert any("PC-1" in line for line in st["logs"])

    assert desktop.clear_reports()["ok"]
    assert desktop.state()["windows_reports"] == []

    # Open URLs requires running server
    assert not desktop.open_console()["ok"]
    assert not desktop.open_windows_page()["ok"]
    desktop._proc = SimpleNamespace(poll=lambda: None)
    desktop._url = "http://192.168.10.132:8765"
    opened = []
    with patch.object(manager.webbrowser, "open", side_effect=opened.append):
        assert desktop.open_console()["ok"]
        assert desktop.open_windows_page()["ok"]
        assert desktop.open_docs()["ok"]
    assert opened == [
        "http://192.168.10.132:8765/",
        "http://192.168.10.132:8765/windows",
        "http://192.168.10.132:8765/docs",
    ]


def test_validate_network_rejects_public_and_bad_ports():
    for host, port in [("8.8.8.8", 8765), ("0.0.0.0", 8765), ("192.168.1.10", 80), ("192.168.1.10", 70000)]:
        with contextlib.suppress(ValueError):
            hub.validate_network(host, port)
            raise AssertionError(f"should fail for {host}:{port}")


def test_desktop_job_list_durations_retry_sample_and_storage_cleanup(tmp_path, monkeypatch):
    from farm import store

    monkeypatch.setattr(manager, "detect", lambda: "192.168.10.132")
    desktop = manager.Desktop(tmp_path)
    q = desktop._q

    # Bring a worker online
    q.key("win-4060", "worker")
    q.claim("win-4060", "LOCAL", ["blender"], label="PC1 · RTX 4060", ip="192.168.10.36")

    # Submit built-in sample from master console
    sample_res = desktop.submit_sample()
    assert sample_res["ok"]
    st = desktop.state()
    assert len(st["jobs"]) == 1
    job_id = st["jobs"][0]["id"]
    assert st["jobs"][0]["status"] == "queued"

    # Worker claims it -> shows up in running_jobs, workers[].job, and desktop.state()["jobs"] with timing
    claimed = q.claim("win-4060", "LOCAL", ["blender"])
    assert claimed["id"] == job_id
    pool = q.pool()
    assert len(pool["running_jobs"]) == 1 and pool["running_jobs"][0]["id"] == job_id
    st_running = desktop.state()
    assert st_running["workers"][0]["job"] == "主控试渲-样片.blend"
    assert st_running["workers"][0]["job_id"] == job_id
    assert st_running["jobs"][0]["worker"] == "win-4060"
    assert st_running["jobs"][0]["worker_ip"] == "192.168.10.36"
    assert st_running["jobs"][0]["started_at"] > 0

    # Cancel from master console, then retry without re-uploading .blend!
    assert desktop.cancel_job(job_id)["ok"]
    assert desktop.state()["jobs"][0]["status"] == "cancelled"
    assert desktop.retry_job(job_id)["ok"]
    assert desktop.state()["jobs"][0]["status"] == "queued"

    # Claim and complete with result (> 40 KB)
    claimed2 = q.claim("win-4060", "LOCAL", ["blender"])
    out = tmp_path / "res.zip"
    out.write_bytes(b"PK\x03\x04" + b"0" * (40 * 1024))
    q.finish("win-4060", claimed2["id"], claimed2["lease"], part=out)
    done_job = desktop.state()["jobs"][0]
    assert done_job["status"] == "succeeded"
    assert done_job["finished_at"] >= done_job["started_at"] > 0
    assert done_job["duration_sec"] >= 0.0

    # Configure auto-cleanup threshold & verify threshold eviction spares running/queued jobs
    monkeypatch.setattr(store, "GIB", 32 * 1024)
    monkeypatch.setattr(store, "MAX_STORAGE", 64 * 32 * 1024)
    # Create a second queued job that must NOT be deleted by auto-cleanup or manual purge
    q_part = tmp_path / "active.part"
    q_part.write_bytes(b"A" * 200)
    active_job = q.submit("local", "active.blend", "blender", "auto", {"all_frames": True}, q_part)

    # Set threshold to 1 unit (32 KB) -> succeeded sample (> 40 KB) is auto-evicted immediately, active job stays!
    pol_res = desktop.set_storage_policy(auto_cleanup=True, threshold_gib=1)
    assert pol_res["ok"]
    remaining_ids = {j["id"] for j in desktop.state()["jobs"]}
    assert job_id not in remaining_ids
    assert active_job["id"] in remaining_ids

    # Manual full cleanup clears finished/failed jobs while keeping queued/running jobs safe
    p_fail = tmp_path / "fail.part"
    p_fail.write_bytes(b"B" * 200)
    fjob = q.submit("local", "fail.blend", "blender", "auto", {"all_frames": True}, p_fail)
    desktop.cancel_job(fjob["id"])
    assert desktop.purge_jobs("failed")["ok"]
    ids_after_failed = {j["id"] for j in desktop.state()["jobs"]}
    assert fjob["id"] not in ids_after_failed and active_job["id"] in ids_after_failed

    # Add a finished job and purge all_done
    p_done = tmp_path / "done.part"
    p_done.write_bytes(b"C" * 200)
    djob = q.submit("local", "done.blend", "blender", "auto", {"all_frames": True}, p_done)
    c_act = q.claim("win-4060", "LOCAL", ["blender"])
    assert c_act["id"] == active_job["id"]
    out_done = tmp_path / "done.out"
    out_done.write_bytes(b"OK")
    q.finish("win-4060", c_act["id"], c_act["lease"], part=out_done)
    assert desktop.purge_jobs("all_done")["ok"]
    # Completed active_job is purged; still-queued djob remains safe
    ids_after_all = {j["id"] for j in desktop.state()["jobs"]}
    assert active_job["id"] not in ids_after_all and djob["id"] in ids_after_all

