"""Tests for Linux host + Windows native NVIDIA workers + Colab unified LAN render pool."""

import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from farm import api, hub, manager, worker
from farm import render as renderer

NETWORK = ("192.168.19.10", 8765)
ORIGIN = "http://192.168.19.10:8765"
SEND = {"Content-Type": "application/octet-stream"}


def test_unified_lan_pool_windows_worker_and_colab_share_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("COLAB_MANAGER_HOME", str(tmp_path))
    monkeypatch.setattr(manager, "detect", lambda: NETWORK[0])
    (tmp_path / "accounts.json").write_text(json.dumps({"accounts": {"acc1": {}}}))
    desktop = manager.Desktop(tmp_path)

    created = desktop.add_worker("win-4090")
    assert created["ok"]
    token = created["token"]
    assert token.startswith("rf_")
    # Secret token must never leak into state or logs.
    assert token not in json.dumps(desktop.state())

    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(desktop._q.path, mode="mine", network=NETWORK, lan=True)

    # Unauthenticated LAN client cannot touch /internal/*
    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        assert client.post("/internal/claim").status_code == 403
        schema = client.get("/openapi.json").json()
        assert "securitySchemes" not in schema["components"]
        assert not any(p.startswith("/internal") for p in schema["paths"])

        sample = client.get("/v1/sample.blend").content
        j_auto1 = client.post("/v1/jobs?name=a.blend&gpu=auto", headers=SEND, content=sample).json()
        j_auto2 = client.post("/v1/jobs?name=b.blend&gpu=auto", headers=SEND, content=sample).json()
        j_local = client.post("/v1/jobs?name=win.blend&gpu=LOCAL", headers=SEND, content=sample).json()
        j_t4 = client.post("/v1/jobs?name=colab.blend&gpu=T4", headers=SEND, content=sample).json()

    # Windows worker from another private subnet authenticates with Bearer key and claims jobs
    win_headers = {"Authorization": "Bearer " + token}
    with TestClient(app, base_url=ORIGIN, client=("10.10.0.5", 50000)) as wclient:
        claim_body = {
            "gpu": "LOCAL",
            "kinds": ["blender"],
            "label": "WIN-PC1 · RTX 4090",
            "platform": "windows",
        }
        # First claim takes auto job #1
        first = wclient.post("/internal/claim", headers=win_headers, json=claim_body)
        assert first.status_code == 200
        job1 = first.json()
        assert job1["id"] == j_auto1["id"]

        # Desktop state shows live Windows node metadata & running job
        workers_state = desktop.state()["workers"]
        assert len(workers_state) == 1
        assert workers_state[0]["name"] == "win-4090"
        assert workers_state[0]["online"] and workers_state[0]["busy"]
        assert workers_state[0]["label"] == "WIN-PC1 · RTX 4090"
        assert workers_state[0]["job"] == "a.blend"

        # Download source, renew lease, upload PNG result
        lease_h = win_headers | {"X-Lease": job1["lease"]}
        assert wclient.get(f"/internal/{job1['id']}/source", headers=lease_h).content == sample
        assert wclient.post(f"/internal/{job1['id']}/renew", headers=lease_h).status_code == 200
        done = wclient.put(
            f"/internal/{job1['id']}/result",
            headers=lease_h | SEND,
            content=b"\x89PNG\r\n\x1a\nresult",
        )
        assert done.status_code == 200

        # Colab T4 worker pulls from the exact same queue and gets auto job #2
        colab_job = desktop._q.claim("slot-t4-1", "T4", ["blender"])
        assert colab_job["id"] == j_auto2["id"]
        desktop._q.finish("slot-t4-1", colab_job["id"], colab_job["lease"], error="done")

        # Next Windows claim takes the explicit LOCAL job (skips T4-only job)
        second = wclient.post("/internal/claim", headers=win_headers, json=claim_body).json()
        assert second["id"] == j_local["id"]

        # Colab T4 worker takes the explicit T4 job
        t4_job = desktop._q.claim("slot-t4-1", "T4", ["blender"])
        assert t4_job["id"] == j_t4["id"]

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

        # A removed worker name can be re-added cleanly without CLI --rotate,
        # while member keys cannot be revoked through remove_worker.
        desktop._q.key("member-1", "member")
        assert not desktop.remove_worker("member-1")["ok"]
        recreated = desktop.add_worker("win-4090")
        assert recreated["ok"] and recreated["token"] != rotated["token"]
        assert recreated["command"].startswith("启动渲染节点.bat --url ")
        assert recreated["setup_url"] == f"{ORIGIN}/windows"
        assert f"irm '{ORIGIN}/windows/install.ps1' | iex" in recreated["ps_command"]
        assert (
            wclient.post(
                "/internal/claim", headers={"Authorization": "Bearer " + recreated["token"]}, json=claim_body
            ).status_code
            == 200
        )


def test_lan_windows_setup_page_script_and_bundle(tmp_path):
    import io
    import zipfile

    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(tmp_path, mode="mine", network=NETWORK, lan=True)

    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        page = client.get("/windows")
        assert page.status_code == 200
        assert "Windows" in page.text and "/static/windows.js" in page.text

        script = client.get("/windows/install.ps1")
        assert script.status_code == 200
        assert not script.text.startswith("\ufeff")
        assert "[CmdletBinding()]" not in script.text
        assert "\nparam(" not in script.text
        assert f'$Url = "{ORIGIN}"' in script.text
        assert f'$Url -eq "{ORIGIN}"' not in script.text
        assert '$BLENDER_VERSION = "5.2.4"' in script.text
        assert "blender-$BLENDER_VERSION-windows-x64.zip" in script.text
        assert "bbd78f8931dc940444da4ff2983374930f9f5c092ae0e330588e9760bb9d967c" in script.text
        assert "{{BASE}}" not in script.text
        assert "/windows/bundle.zip" in script.text
        assert "/windows/enroll" in script.text
        assert "/windows/report" in script.text

        dl_script = client.get("/windows/install.ps1?download=1")
        assert dl_script.status_code == 200
        assert dl_script.text.startswith("\ufeff")

        bat = client.get("/windows/setup.bat")
        assert bat.status_code == 200
        assert f"{ORIGIN}/windows/install.ps1" in bat.text
        assert "System.Net.WebProxy" in bat.text
        assert "/windows/report" in bat.text
        assert "\r\n" in bat.text
        bat1 = client.get("/windows/setup.bat?device=1")
        assert bat1.status_code == 200
        assert "$env:FARM_DEVICE='1';" in bat1.text

        # Script and manual failure reports are stored, token-scrubbed, listed, and clearable
        rep = client.post(
            "/windows/report",
            json={
                "hostname": "WIN-TEST",
                "step": "2/5 检查 Blender",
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
        assert listed[0]["hostname"] == "WIN-TEST"
        assert "rf_secret" not in listed[0]["message"] and "rf_***" in listed[0]["message"]
        assert "rf_another" not in listed[0]["detail"] and "rf_***" in listed[0]["detail"]
        assert client.delete("/windows/reports").status_code == 200
        assert client.get("/windows/reports").json()["reports"] == []

        # Same-subnet Windows host can auto-enroll without manual key copy
        enrolled = client.post("/windows/enroll", json={"name": "win-STUDIO PC-gpu0"})
        assert enrolled.status_code == 200
        info = enrolled.json()
        assert info["name"] == "win-STUDIO-PC-gpu0"
        assert info["token"].startswith("rf_")
        assert info["url"] == ORIGIN
        # Re-enrolling the same hostname cleanly rotates the worker key and can claim immediately
        re_enrolled = client.post("/windows/enroll", json={"name": "win-STUDIO PC-gpu0"}).json()
        assert re_enrolled["name"] == info["name"] and re_enrolled["token"] != info["token"]
        claim = client.post(
            "/internal/claim",
            headers={"Authorization": "Bearer " + re_enrolled["token"]},
            json={"gpu": "LOCAL", "kinds": ["blender"], "label": "STUDIO · RTX 4090", "platform": "windows"},
        )
        assert claim.status_code == 200

        # A second cloned Windows PC with the exact same hostname must get a distinct name
        # and must NOT invalidate the first PC's key.
        with TestClient(app, base_url=ORIGIN, client=("192.168.19.52", 41001)) as pc2:
            pc2_enrolled = pc2.post("/windows/enroll", json={"name": "win-STUDIO PC-gpu0"}).json()
            assert pc2_enrolled["name"] == "win-STUDIO-PC-gpu0-52"
            assert pc2_enrolled["token"] != re_enrolled["token"]
            assert (
                pc2.post(
                    "/internal/claim",
                    headers={"Authorization": "Bearer " + pc2_enrolled["token"]},
                    json={"gpu": "LOCAL", "kinds": ["blender"], "platform": "windows"},
                ).status_code
                == 200
            )
        # First PC's key is still valid!
        assert (
            client.post(
                "/internal/claim",
                headers={"Authorization": "Bearer " + re_enrolled["token"]},
                json={"gpu": "LOCAL", "kinds": ["blender"], "platform": "windows"},
            ).status_code
            == 200
        )

        bundle = client.get("/windows/bundle.zip")
        assert bundle.status_code == 200
        assert bundle.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(bundle.content)) as zf:
            names = set(zf.namelist())
        assert {
            "farm/__init__.py",
            "farm/render.py",
            "farm/worker.py",
            "windows/run_worker.py",
            "windows/启动渲染节点.bat",
        }.issubset(names)
        assert not any(".state" in n or n.endswith(".key") for n in names)

        # Setup routes must not pollute OpenAPI schema
        schema = client.get("/openapi.json").json()
        assert not any(p.startswith("/windows") for p in schema["paths"])

    # Off-subnet client cannot auto-enroll or post/read failure reports
    with TestClient(app, base_url=ORIGIN, client=("10.10.0.5", 50000)) as outside:
        assert outside.post("/windows/enroll", json={"name": "rogue"}).status_code == 403
        assert outside.post("/windows/report", json={"message": "err"}).status_code == 403
        assert outside.get("/windows/reports").status_code == 403

    # Team mode never exposes unauthenticated /windows/enroll or /windows/report
    team_app = api.create_app(tmp_path / "team", mode="team")
    with TestClient(team_app) as tclient:
        assert tclient.post("/windows/enroll", json={"name": "win-1"}).status_code == 404
        assert tclient.post("/windows/report", json={"message": "err"}).status_code == 404


def test_local_nvidia_renderer_and_optix_cuda_selection(monkeypatch, tmp_path):
    renderer.validate("blender", {"engine": "cycles", "samples": 16}, "LOCAL")
    renderer.validate("blender", {"engine": "eevee", "samples": 16}, "LOCAL")
    monkeypatch.setattr(renderer, "_binary", lambda name: name)
    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "NVIDIA GeForce RTX 4090\n")
    renderer._verify_gpu("LOCAL", tmp_path)

    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "No devices were found\n")
    with pytest.raises(RuntimeError, match="NVIDIA"):
        renderer._verify_gpu("LOCAL", tmp_path)

    # Multi-GPU native mode verifies the requested FARM_GPU_INDEX and rejects out-of-range indices.
    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: "NVIDIA GeForce RTX 3060\nTesla T4\n")
    monkeypatch.setenv("FARM_GPU_INDEX", "1")
    renderer._verify_gpu("T4", tmp_path)
    renderer._verify_gpu("LOCAL", tmp_path)
    with pytest.raises(RuntimeError, match="显卡不匹配"):
        renderer._verify_gpu("L4", tmp_path)
    monkeypatch.setenv("FARM_GPU_INDEX", "2")
    with pytest.raises(RuntimeError, match="索引为 2"):
        renderer._verify_gpu("LOCAL", tmp_path)
    monkeypatch.delenv("FARM_GPU_INDEX", raising=False)

    # CLI omits --cycles-device for LOCAL so embedded script can pick OptiX -> CUDA
    cmd = renderer._blender("LOCAL", tmp_path / "a.blend", tmp_path / "out.png", {"engine": "cycles"})
    assert "--cycles-device" not in cmd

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

    # Non-RTX card without OptiX falls back cleanly to CUDA
    prefs.devices = [cuda_dev, cpu_dev]
    cuda_dev.use = False
    cpu_dev.use = True
    exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102
    assert prefs.compute_device_type == "CUDA"
    assert cuda_dev.use and not cpu_dev.use

    # Out-of-range FARM_GPU_INDEX on multi-GPU LOCAL fails instead of falling back to GPU 0
    optix_dev2 = SimpleNamespace(type="OPTIX", name="NVIDIA GeForce RTX 4080", use=False)
    prefs.devices = [optix_dev, optix_dev2, cpu_dev]
    monkeypatch.setenv("FARM_GPU_INDEX", "5")
    with pytest.raises(RuntimeError, match="out of range"):
        exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102
    monkeypatch.delenv("FARM_GPU_INDEX", raising=False)


def test_worker_binary_chunking_and_invalid_job_options(tmp_path):
    blob = b"a\nb\nc\nd" * 100
    f = tmp_path / "out.png"
    f.write_bytes(blob)
    with f.open("rb") as handle:
        chunks = list(worker._iter_file(handle, chunk_size=256))
    assert b"".join(chunks) == blob
    assert len(chunks) == 3

    calls = []

    class DummyResp:
        def raise_for_status(self):
            return self

    class DummyClient:
        def post(self, path, **kwargs):
            calls.append((path, kwargs))
            return DummyResp()

    args = SimpleNamespace(gpu="CPU")
    bad_job = {
        "id": "a" * 32,
        "lease": "b" * 48,
        "kind": "blender",
        "options": {"engine": "eevee"},
        "input_bytes": 16,
    }
    worker.process(DummyClient(), args, bad_job)
    assert len(calls) == 1
    assert calls[0][0] == f"/internal/{'a' * 32}/fail"
    assert calls[0][1]["params"] == {"code": "render"}


def test_windows_launcher_rejects_empty_url(tmp_path, monkeypatch):
    from windows import run_worker

    monkeypatch.setattr(run_worker, "CONFIG_DIR", tmp_path / ".win-node")
    monkeypatch.setattr(run_worker, "_ensure_httpx", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run_worker.py"])
    for bad_url in ("", "http://", "http:"):
        inputs = iter([bad_url, "rf_dummy_key"])
        monkeypatch.setattr("builtins.input", lambda _prompt="", it=inputs: next(it))
        assert run_worker.main() == 1
        assert not (tmp_path / ".win-node" / "node-gpu0.json").exists()


def test_native_worker_command_and_env(tmp_path, monkeypatch):
    args = SimpleNamespace(demo=False, native=True, gpu="LOCAL", device=1, blender=tmp_path / "blender.exe")
    cmd = worker.command(args, "blender", tmp_path, {"options": {"frame": 3}})
    assert cmd[:4] == [sys.executable, "-P", "-m", "farm.render"]
    assert "docker" not in cmd
    assert "--gpu" in cmd and cmd[cmd.index("--gpu") + 1] == "LOCAL"
    env = worker._worker_env(args)
    assert env["CUDA_VISIBLE_DEVICES"] == "1"
    assert env["FARM_GPU_INDEX"] == "1"
    assert env["BLENDER_BIN"].endswith("blender.exe")

    # PyInstaller frozen exe mode invokes itself with --run-render instead of -m farm.render
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen_cmd = worker.command(args, "blender", tmp_path, {"options": {"frame": 3}})
    assert frozen_cmd[:2] == [sys.executable, "--run-render"]
    assert "-m" not in frozen_cmd


def test_linux_subnet_and_ip_detection():
    ip_out = "2: eth0    inet 192.168.50.10/23 brd 192.168.51.255 scope global eth0\n"
    with patch.object(hub.sys, "platform", "linux"), patch.object(
        hub.subprocess, "check_output", return_value=ip_out
    ):
        assert str(hub.lan_subnet("192.168.50.10")) == "192.168.50.0/23"


def test_clipboard_helpers():
    with (
        patch.object(manager.sys, "platform", "linux"),
        patch.object(
            manager.shutil, "which", side_effect=lambda name: "/usr/bin/xclip" if name == "xclip" else None
        ),
        patch.object(manager.subprocess, "run") as run,
    ):
        manager._copy("hello")
        assert run.call_args.args[0] == ["/usr/bin/xclip", "-selection", "clipboard"]
        assert run.call_args.kwargs["input"] == b"hello"

    with patch.object(manager.sys, "platform", "win32"), patch.object(manager.subprocess, "run") as run:
        manager._copy("hello")
        assert run.call_args.args[0] == ["clip"]
        assert run.call_args.kwargs["input"] == "hello".encode("utf-16le")


def test_whole_shot_sequence_render_validation_and_zip_output(tmp_path, monkeypatch):
    import zipfile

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

    # Verify single-process multi-frame loop in _BLENDER_SCRIPT
    rendered_files = []
    frames_dir = tmp_path / "seq_frames"
    scene = SimpleNamespace(
        frame_start=3,
        frame_end=5,
        render=SimpleNamespace(
            resolution_x=64,
            resolution_y=64,
            resolution_percentage=100,
            image_settings=SimpleNamespace(),
            filepath="",
        ),
        frame_set=lambda n: None,
        eevee=SimpleNamespace(),
        display=SimpleNamespace(),
        cycles=SimpleNamespace(),
    )
    cuda_dev = SimpleNamespace(type="CUDA", name="NVIDIA RTX 4060", use=False)
    prefs = SimpleNamespace(
        compute_device_type="NONE",
        devices=[cuda_dev],
        refresh_devices=lambda: None,
        has_active_device=lambda: cuda_dev.use,
    )

    def fake_render(write_still=False):
        assert write_still
        p = tmp_path / scene.render.filepath
        p.write_bytes(b"\x89PNG\r\n\x1a\nframe")
        rendered_files.append(p.name)
        return {"FINISHED"}

    bpy_stub = SimpleNamespace(
        context=SimpleNamespace(
            scene=scene,
            preferences=SimpleNamespace(addons={"cycles": SimpleNamespace(preferences=prefs)}),
        ),
        ops=SimpleNamespace(
            wm=SimpleNamespace(open_mainfile=lambda **kw: {"FINISHED"}),
            render=SimpleNamespace(render=fake_render),
        ),
        utils=SimpleNamespace(blend_paths=lambda **kw: []),
    )
    monkeypatch.setitem(sys.modules, "bpy", bpy_stub)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "blender",
            "--",
            "LOCAL",
            str(tmp_path / "shot.blend"),
            str(frames_dir),
            json.dumps({"all_frames": True, "engine": "cycles", "samples": 4}),
            "normal",
        ],
    )
    exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102
    assert rendered_files == ["0003.png", "0004.png", "0005.png"]

    # Verify _execute packs rendered PNG frames into a ZIP
    src = tmp_path / "shot.blend"
    src.write_bytes(b"BLENDER")
    dest = tmp_path / "shot.zip"
    monkeypatch.setattr(renderer, "_binary", lambda name: name)
    monkeypatch.setattr(renderer, "_verify_gpu", lambda gpu, work: None)

    def fake_run(argv, work):
        out_dir = tmp_path / argv[argv.index("--") + 3]
        out_dir.mkdir(parents=True, exist_ok=True)
        for n in (1, 2):
            (out_dir / f"{n:04d}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([n]))

    monkeypatch.setattr(renderer, "_run", fake_run)
    renderer.render("blender", src, dest, {"frame": 1, "frame_end": 2}, "LOCAL")
    with zipfile.ZipFile(dest) as zf:
        assert sorted(zf.namelist()) == ["0001.png", "0002.png"]

    # Worker command uses .zip for sequence jobs and configures GPU shader cache
    args = SimpleNamespace(demo=False, native=True, gpu="LOCAL", device=0, blender=None)
    cmd = worker.command(args, "blender", tmp_path, {"options": {"all_frames": True}})
    assert cmd[-1].endswith("output.zip")
    assert "FARM_GPU_CACHE" in worker._worker_env(args)

    # API accepts all_frames=true and returns .zip Content-Disposition
    with patch.object(hub.sys, "platform", "test"):
        app = api.create_app(tmp_path / "api", mode="mine", network=NETWORK, lan=True)
    wtoken = app.state.queue.key("win-seq", "worker")
    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        # Single-frame submission is rejected in LAN mode; omitting frame defaults to all_frames=True
        assert (
            client.post(
                "/v1/jobs?name=EP02_S08.blend&gpu=auto&engine=eevee&frame=5",
                headers=SEND,
                content=b"BLENDER-SHOT",
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/jobs?name=EP02_S08.blend&gpu=auto&engine=eevee&all_frames=false",
                headers=SEND,
                content=b"BLENDER-SHOT",
            ).status_code
            == 422
        )
        job = client.post(
            "/v1/jobs?name=EP02_S08.blend&gpu=auto&engine=eevee&samples=24",
            headers=SEND,
            content=b"BLENDER-SHOT",
        )
        assert job.status_code == 202, job.text
        jid = job.json()["id"]
        assert job.json()["options"]["all_frames"] is True
        wh = {"Authorization": "Bearer " + wtoken}
        claimed = client.post(
            "/internal/claim", headers=wh, json={"gpu": "LOCAL", "kinds": ["blender"], "platform": "windows"}
        ).json()
        assert claimed["id"] == jid and claimed["options"]["all_frames"] is True
        up = client.put(
            f"/internal/{jid}/result",
            headers=wh | {"X-Lease": claimed["lease"]} | SEND,
            content=dest.read_bytes(),
        )
        assert up.status_code == 200
        dl = client.get(f"/v1/jobs/{jid}/result")
        assert dl.status_code == 200
        assert ".zip" in dl.headers["content-disposition"]


def test_storage_lru_eviction_prevents_507_on_old_finished_jobs(tmp_path, monkeypatch):
    from farm import store

    monkeypatch.setattr(store, "MAX_STORAGE", 64)
    monkeypatch.setattr(store, "EVICT_GRACE", 60)
    q = store.Queue(tmp_path)

    # Create an old succeeded job occupying 40 bytes (20 src + 20 out)
    p1 = tmp_path / "p1.part"
    p1.write_bytes(b"x" * 20)
    j1 = q.submit("local", "old.blend", "blender", "LOCAL", {"all_frames": True}, p1)
    claimed = q.claim("w1", "LOCAL", ["blender"])
    out1 = tmp_path / "out1.part"
    out1.write_bytes(b"y" * 20)
    q.finish("w1", claimed["id"], claimed["lease"], part=out1)
    with q.db() as db:
        db.execute("UPDATE jobs SET updated_at=? WHERE id=?", (1_000_000.0, j1["id"]))

    # Submitting a new 30-byte job would exceed 64 bytes, so the old finished job is auto-evicted.
    p2 = tmp_path / "p2.part"
    p2.write_bytes(b"z" * 30)
    j2 = q.submit("local", "new.blend", "blender", "LOCAL", {"all_frames": True}, p2)
    assert j2["status"] == "queued"
    assert not (q.files / (j1["id"] + ".src")).exists()
    assert not (q.files / (j1["id"] + ".out")).exists()
    assert (q.files / (j2["id"] + ".src")).exists()
