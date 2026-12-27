"""Tests for Linux host + Windows native NVIDIA render-node.exe LAN cluster."""

import io
import json
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from farm import api, hub, manager, worker
from farm import render as renderer

NETWORK = ("192.168.19.10", 8765)
ORIGIN = "http://192.168.19.10:8765"
SEND = {"Content-Type": "application/octet-stream"}


def test_lan_windows_cluster_dispatch_remote_control_and_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "detect", lambda: NETWORK[0])
    desktop = manager.Desktop(tmp_path)

    created = desktop.add_worker("win-4090")
    assert created["ok"]
    token = created["token"]
    assert token.startswith("rf_")
    assert token not in json.dumps(desktop.state())

    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(desktop._q.path, mode="mine", network=NETWORK, lan=True)

    # Unauthenticated LAN client cannot touch /internal/* and cannot override coordinator scheduling
    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        assert client.post("/internal/claim").status_code == 403
        schema = client.get("/openapi.json").json()
        assert "securitySchemes" not in schema["components"]
        assert not any(p.startswith("/internal") for p in schema["paths"])

        sample = client.get("/v1/sample.blend").content
        # Callers cannot pick GPU/node
        assert client.post("/v1/jobs?name=bad.blend&gpu=LOCAL", headers=SEND, content=sample).status_code == 422
        assert client.post("/v1/jobs?name=bad.blend&worker=win-4090", headers=SEND, content=sample).status_code == 422

        j1 = client.post("/v1/jobs?name=a.blend", headers=SEND, content=sample).json()
        j2 = client.post("/v1/jobs?name=b.blend", headers=SEND, content=sample).json()
        assert j1["gpu"] == "auto" and j2["gpu"] == "auto"
        assert j1["options"]["all_frames"] is True

    # Windows worker authenticates with Bearer key and reports full telemetry
    win_headers = {"Authorization": "Bearer " + token}
    with TestClient(app, base_url=ORIGIN, client=("10.10.0.5", 50000)) as wclient:
        claim_body = {
            "gpu": "LOCAL",
            "kinds": ["blender"],
            "label": "WIN-PC1 · RTX 4090",
            "platform": "windows",
            "blender": "Blender 5.2.4",
            "disk_free_gb": 210.5,
            "version": "0.3.0",
            "uptime_sec": 300.0,
        }
        first = wclient.post("/internal/claim", headers=win_headers, json=claim_body)
        assert first.status_code == 200
        job1 = first.json()
        assert job1["id"] == j1["id"]

        # Desktop state shows live Windows node telemetry & running job
        workers_state = desktop.state()["workers"]
        assert len(workers_state) == 1
        assert workers_state[0]["name"] == "win-4090"
        assert workers_state[0]["online"] and workers_state[0]["busy"]
        assert workers_state[0]["label"] == "WIN-PC1 · RTX 4090"
        assert workers_state[0]["blender"] == "Blender 5.2.4"
        assert workers_state[0]["disk_free_gb"] == 210.5
        assert workers_state[0]["ip"] == "10.10.0.5"
        assert workers_state[0]["job"] == "a.blend"

        # Download source, renew lease, upload ZIP result
        lease_h = win_headers | {"X-Lease": job1["lease"]}
        assert wclient.get(f"/internal/{job1['id']}/source", headers=lease_h).content == sample
        assert wclient.post(f"/internal/{job1['id']}/renew", headers=lease_h).status_code == 200
        done = wclient.put(
            f"/internal/{job1['id']}/result",
            headers=lease_h | SEND,
            content=b"PK\x03\x04zipdata",
        )
        assert done.status_code == 200

        # Coordinator pauses node -> next claim delivers pause command, subsequent claim gets None
        assert desktop.control_worker("win-4090", "pause")["ok"]
        cmd_res = wclient.post("/internal/claim", headers=win_headers, json=claim_body).json()
        assert cmd_res["command"]["action"] == "pause"
        ack = wclient.post(
            f"/internal/command/{cmd_res['command']['id']}/ack",
            headers=win_headers,
            json={"ok": True, "message": "已暂停"},
        )
        assert ack.status_code == 200
        # While paused, worker does NOT receive j2
        assert wclient.post("/internal/claim", headers=win_headers, json=claim_body | {"paused": True}).json() is None

        # Coordinator resumes node -> worker receives resume command then claims j2
        assert desktop.control_worker("win-4090", "resume")["ok"]
        cmd_res2 = wclient.post("/internal/claim", headers=win_headers, json=claim_body).json()
        assert cmd_res2["command"]["action"] == "resume"
        wclient.post(
            f"/internal/command/{cmd_res2['command']['id']}/ack",
            headers=win_headers,
            json={"ok": True, "message": "已恢复"},
        )
        # Low-disk protection: < 2 GB free skips dispatch
        low_disk = wclient.post(
            "/internal/claim", headers=win_headers, json=claim_body | {"disk_free_gb": 1.2}
        ).json()
        assert low_disk is None
        # Normal disk claims j2
        job2 = wclient.post("/internal/claim", headers=win_headers, json=claim_body).json()
        assert job2["id"] == j2["id"]

        # Rotate invalidates old token; revoke removes node
        rotated = desktop.rotate_worker("win-4090")
        assert rotated["ok"] and rotated["token"] != token
        assert wclient.post("/internal/claim", headers=win_headers, json=claim_body).status_code == 401
        assert (
            wclient.post(
                "/internal/claim", headers={"Authorization": "Bearer " + rotated["token"]}, json=claim_body
            ).status_code
            == 200
        )
        assert desktop.remove_worker("win-4090")["ok"]
        assert desktop.state()["workers"] == []
        assert (
            wclient.post(
                "/internal/claim", headers={"Authorization": "Bearer " + rotated["token"]}, json=claim_body
            ).status_code
            == 401
        )

        # Member keys cannot be revoked through remove_worker; removed worker names can be recreated
        desktop._q.key("member-1", "member")
        assert not desktop.remove_worker("member-1")["ok"]
        recreated = desktop.add_worker("win-4090")
        assert recreated["ok"] and recreated["token"] != rotated["token"]
        assert recreated["command"].startswith("render-node.exe --url ")
        assert recreated["setup_url"] == f"{ORIGIN}/windows"


def test_lan_windows_exe_download_enroll_and_reports(tmp_path):
    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(tmp_path, mode="mine", network=NETWORK, lan=True)

    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        page = client.get("/windows")
        assert page.status_code == 200
        assert "render-node.exe" in page.text and "/static/windows.js" in page.text

        # Before exe is cached
        info0 = client.get("/windows/exe-info").json()
        assert info0["available"] is False
        assert client.get("/windows/render-node.exe").status_code == 404

        # Place fake render-node.exe into state dir
        fake_exe = b"MZ" + b"render-node-binary" * 100
        (tmp_path / "render-node.exe").write_bytes(fake_exe)
        info1 = client.get("/windows/exe-info").json()
        assert info1["available"] is True and info1["size"] == len(fake_exe) and len(info1["sha256"]) == 64
        dl = client.get("/windows/render-node.exe")
        assert dl.status_code == 200 and dl.content == fake_exe

        # Failure reports are stored, token-scrubbed, listed, and clearable
        rep = client.post(
            "/windows/report",
            json={
                "hostname": "WIN-TEST",
                "step": "检查 Blender",
                "status": "failed",
                "message": "Blender missing near rf_secret_token_12345",
                "detail": "trace with rf_another_secret_67890",
                "gpu": "0, NVIDIA RTX 4090",
                "source": "script",
            },
        )
        assert rep.status_code == 200
        listed = client.get("/windows/reports").json()["reports"]
        assert len(listed) == 1
        assert "rf_secret" not in listed[0]["message"] and "rf_***" in listed[0]["message"]
        assert "rf_another" not in listed[0]["detail"] and "rf_***" in listed[0]["detail"]
        assert client.delete("/windows/reports").status_code == 200
        assert client.get("/windows/reports").json()["reports"] == []

        # Same-subnet Windows host can auto-enroll without manual key copy
        enrolled = client.post("/windows/enroll", json={"name": "win-STUDIO PC-gpu0"}).json()
        assert enrolled["name"] == "win-STUDIO-PC-gpu0" and enrolled["token"].startswith("rf_")
        # Cloned Windows hostname on another LAN IP gets distinct name without kicking the first PC
        with TestClient(app, base_url=ORIGIN, client=("192.168.19.52", 41001)) as pc2:
            pc2_enrolled = pc2.post("/windows/enroll", json={"name": "win-STUDIO PC-gpu0"}).json()
            assert pc2_enrolled["name"] == "win-STUDIO-PC-gpu0-52"
            assert pc2_enrolled["token"] != enrolled["token"]
        assert (
            client.post(
                "/internal/claim",
                headers={"Authorization": "Bearer " + enrolled["token"]},
                json={"gpu": "LOCAL", "kinds": ["blender"], "platform": "windows"},
            ).status_code
            == 200
        )

        # Bundle zip excludes old bat/ps1 and state secrets
        bundle = client.get("/windows/bundle.zip")
        assert bundle.status_code == 200
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as zf:
            names = set(zf.namelist())
        assert {"farm/__init__.py", "farm/render.py", "farm/worker.py", "windows/run_worker.py"}.issubset(names)
        assert not any(n.endswith((".bat", ".ps1", ".key")) for n in names)

        # Internal /windows routes never leak into OpenAPI schema
        schema = client.get("/openapi.json").json()
        assert not any(p.startswith("/windows") for p in schema["paths"])

    # Off-subnet client cannot auto-enroll or read/write reports
    with TestClient(app, base_url=ORIGIN, client=("10.10.0.5", 50000)) as outside:
        assert outside.post("/windows/enroll", json={"name": "rogue"}).status_code == 403
        assert outside.post("/windows/report", json={"message": "err"}).status_code == 403
        assert outside.get("/windows/reports").status_code == 403


def test_local_nvidia_renderer_and_optix_cuda_selection(monkeypatch, tmp_path):
    renderer.validate("blender", {"engine": "cycles", "samples": 16}, "LOCAL")
    renderer.validate("blender", {"engine": "eevee", "samples": 16}, "LOCAL")
    monkeypatch.setattr(renderer, "_binary", lambda name: name)
    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "NVIDIA GeForce RTX 4090\n")
    renderer._verify_gpu("LOCAL", tmp_path)

    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "No devices were found\n")
    with pytest.raises(RuntimeError, match="NVIDIA"):
        renderer._verify_gpu("LOCAL", tmp_path)

    # Multi-GPU native mode verifies FARM_GPU_INDEX and rejects out-of-range indices
    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "NVIDIA GeForce RTX 3060\nNVIDIA GeForce RTX 4060\n")
    monkeypatch.setenv("FARM_GPU_INDEX", "1")
    renderer._verify_gpu("LOCAL", tmp_path)
    monkeypatch.setenv("FARM_GPU_INDEX", "2")
    with pytest.raises(RuntimeError, match="索引为 2"):
        renderer._verify_gpu("LOCAL", tmp_path)
    monkeypatch.delenv("FARM_GPU_INDEX", raising=False)

    # Verify OptiX priority and CUDA fallback inside _BLENDER_SCRIPT
    scene = SimpleNamespace(
        render=SimpleNamespace(),
        frame_set=lambda n: None,
        eevee=SimpleNamespace(),
        display=SimpleNamespace(),
        cycles=SimpleNamespace(),
    )
    optix_dev = SimpleNamespace(type="OPTIX", name="NVIDIA GeForce RTX 4090", use=False)
    cuda_dev = SimpleNamespace(type="CUDA", name="NVIDIA GeForce RTX 4090", use=False)
    cpu_dev = SimpleNamespace(type="CPU", name="CPU", use=True)
    prefs = SimpleNamespace(
        compute_device_type="NONE",
        devices=[optix_dev, cuda_dev, cpu_dev],
        refresh_devices=lambda: None,
        has_active_device=lambda: any(d.use for d in prefs.devices),
    )
    preferences = SimpleNamespace(addons={"cycles": SimpleNamespace(preferences=prefs)})
    monkeypatch.setitem(
        sys.modules, "bpy", SimpleNamespace(context=SimpleNamespace(scene=scene, preferences=preferences))
    )
    monkeypatch.setattr(
        sys, "argv", ["blender", "--", "LOCAL", "", "out.png", json.dumps({"engine": "cycles"}), "normal"]
    )
    exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102
    assert prefs.compute_device_type == "OPTIX"
    assert optix_dev.use and not cpu_dev.use and scene.cycles.device == "GPU"

    prefs.devices = [cuda_dev, cpu_dev]
    cuda_dev.use = False
    cpu_dev.use = True
    exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102
    assert prefs.compute_device_type == "CUDA"
    assert cuda_dev.use and not cpu_dev.use


def test_local_directory_auto_cleanup(tmp_path):
    work = tmp_path / ".work"
    logs = tmp_path / "logs"
    work.mkdir()
    logs.mkdir()

    # Create stale job temp dir, leftover zip/part, and a protected non-temp file
    stale_dir = work / "job-abc123"
    stale_dir.mkdir()
    (stale_dir / "input.blend").write_bytes(b"x" * 2048)
    (work / "blender-5.2.4.zip").write_bytes(b"y" * 1024)
    (work / "keep.txt").write_bytes(b"keep")

    # Create 15 log files (cleanup keeps newest 10)
    for i in range(15):
        p = logs / f"node-{i:02d}.log"
        p.write_bytes(b"log" * 100)

    # With max_age_sec=600, freshly created work items are spared, but excess logs (>10) are trimmed
    removed1, freed1 = worker.cleanup_local_storage(work, logs, max_age_sec=600)
    assert removed1 == 5 and freed1 == 5 * 300
    assert stale_dir.exists()

    # With max_age_sec=0 (startup or remote cleanup), all temp items are removed while keep.txt stays
    removed2, freed2 = worker.cleanup_local_storage(work, logs, max_age_sec=0)
    assert removed2 == 2 and freed2 == 3072
    assert not stale_dir.exists()
    assert not (work / "blender-5.2.4.zip").exists()
    assert (work / "keep.txt").exists()


def test_windows_updater_script_and_clean_pyinstaller_env(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/_MEI99999", raising=False)
    cleaned = worker._clean_pyinstaller_env(
        {
            "PATH": "/tmp/_MEI99999:/usr/bin",
            "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEI99999",
            "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_MEIPASS2": "/tmp/_MEI99999",
            "KEEP_ME": "ok",
        }
    )
    assert cleaned["KEEP_ME"] == "ok"
    assert "_PYI_APPLICATION_HOME_DIR" not in cleaned
    assert "_PYI_PARENT_PROCESS_LEVEL" not in cleaned
    assert "_MEIPASS2" not in cleaned
    assert "/tmp/_MEI99999" not in cleaned["PATH"]

    staged = tmp_path / "update-1234.exe"
    target = tmp_path / "render-node.exe"
    script = worker._build_windows_updater_script(staged, target)
    assert "\r\n" in script
    assert "chcp 65001 >nul" in script
    assert f'move /Y "{staged}" "{target}"' in script
    assert f'start "" /D "{tmp_path}" "{target}"' in script
    assert '\\"' not in script
    assert "//" not in script


def test_windows_node_gui_line_parser_and_timer():
    from windows import node_gui

    assert node_gui.format_duration(0) == "00:00"
    assert node_gui.format_duration(75) == "01:15"
    assert node_gui.format_duration(3665) == "1:01:05"
    assert node_gui.parse_worker_line("就绪 · PC1 · RTX 4060 · LOCAL") == {"status": "idle", "job": ""}
    assert node_gui.parse_worker_line("开始 abcd1234 · blender · LOCAL") == {
        "status": "rendering",
        "job": "abcd1234 · blender · LOCAL",
    }
    assert node_gui.parse_worker_line("完成 abcd1234（用时 12.3s）") == {
        "status": "idle",
        "job": "",
        "completed_inc": 1,
    }
    assert node_gui.parse_worker_line("收到主控指令：pause (12345678)") == {"status": "paused", "job": ""}
    assert node_gui.parse_worker_line("收到主控指令：resume (12345678)") == {"status": "idle"}
    assert node_gui.parse_worker_line("收到主控指令：update (12345678)") == {"status": "updating"}
    assert node_gui.parse_worker_line("调度器连接异常（ConnectError），2s 后自动重连…") == {
        "status": "reconnecting"
    }


def test_windows_launcher_helpers_and_url_validation(tmp_path, monkeypatch):
    from windows import run_worker

    assert run_worker._validate_url("http://192.168.10.132:8765/") == "http://192.168.10.132:8765"
    assert run_worker._validate_url("192.168.10.132:8765") == "http://192.168.10.132:8765"
    for bad in ("", "http://", "http://192.168.10.132:8765/path", "http://u:p@192.168.10.132:8765"):
        assert run_worker._validate_url(bad) == ""

    monkeypatch.setattr(run_worker, "CONFIG_DIR", tmp_path / ".win-node")
    name1 = run_worker._default_node_name(0)
    name2 = run_worker._default_node_name(0)
    assert name1 == name2 and name1.startswith("win-") and name1.endswith("-gpu0") and len(name1) <= 48

    # --reset with invalid URL returns exit code 1 cleanly without saving config
    monkeypatch.setattr(run_worker, "_ensure_httpx", lambda: None)
    monkeypatch.setattr(run_worker, "WORK_DIR", tmp_path / ".work")
    monkeypatch.setattr(run_worker, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(sys, "argv", ["run_worker.py", "--reset", "--no-install"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": "http://")
    assert run_worker.main() == 1
    assert not (tmp_path / ".win-node" / "node-gpu0.json").exists()


def test_native_worker_command_and_env(tmp_path, monkeypatch):
    args = SimpleNamespace(demo=False, native=True, gpu="LOCAL", device=1, blender=tmp_path / "blender.exe")
    cmd = worker.command(args, "blender", tmp_path, {"options": {"all_frames": True}})
    assert cmd[:4] == [sys.executable, "-P", "-m", "farm.render"]
    assert cmd[-1].endswith("output.zip")
    env = worker._worker_env(args)
    assert env["CUDA_VISIBLE_DEVICES"] == "1"
    assert env["FARM_GPU_INDEX"] == "1"
    assert env["BLENDER_BIN"].endswith("blender.exe")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen_cmd = worker.command(args, "blender", tmp_path, {"options": {"all_frames": True}})
    assert frozen_cmd[:2] == [sys.executable, "--run-render"]
    assert "-m" not in frozen_cmd


def test_whole_shot_sequence_render_and_lru_eviction(tmp_path, monkeypatch):
    from farm import store

    renderer.validate("blender", {"all_frames": True, "engine": "eevee", "samples": 24}, "LOCAL")
    renderer.validate("blender", {"frame": 10, "frame_end": 20, "frame_step": 2}, "LOCAL")
    for bad in (
        {"all_frames": True, "frame_end": 10},
        {"frame": 20, "frame_end": 10},
        {"frame": 1, "frame_step": 2},
        {"frame": 1, "frame_end": 6000},
    ):
        with pytest.raises(ValueError):
            renderer.validate("blender", bad, "LOCAL")

    # LRU eviction prevents 507 on old finished jobs
    monkeypatch.setattr(store, "MAX_STORAGE", 64)
    monkeypatch.setattr(store, "EVICT_GRACE", 60)
    q = store.Queue(tmp_path)
    p1 = tmp_path / "p1.part"
    p1.write_bytes(b"x" * 20)
    j1 = q.submit("local", "old.blend", "blender", "auto", {"all_frames": True}, p1)
    claimed = q.claim("w1", "LOCAL", ["blender"])
    out1 = tmp_path / "out1.part"
    out1.write_bytes(b"y" * 20)
    q.finish("w1", claimed["id"], claimed["lease"], part=out1)
    with q.db() as db:
        db.execute("UPDATE jobs SET updated_at=? WHERE id=?", (1_000_000.0, j1["id"]))
    p2 = tmp_path / "p2.part"
    p2.write_bytes(b"z" * 30)
    j2 = q.submit("local", "new.blend", "blender", "auto", {"all_frames": True}, p2)
    assert j2["status"] == "queued"
    assert not (q.files / (j1["id"] + ".src")).exists()
    assert not (q.files / (j1["id"] + ".out")).exists()
    assert (q.files / (j2["id"] + ".src")).exists()
