import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from farm import render as renderer


@pytest.mark.parametrize(
    ("kind", "options", "gpu"),
    [
        ("ffmpeg", {"height": "720"}, "CPU"),
        ("ffmpeg", {"height": True}, "CPU"),
        ("ffmpeg", {"input": "http://example.test"}, "CPU"),
        ("ffmpeg", [], "CPU"),
        ("ffmpeg", {}, "L40"),
        ("blender", {"samples": 0}, "CPU"),
        ("blender", {"samples": 4097}, "CPU"),
        ("blender", {"frame": -1}, "CPU"),
        ("blender", {"frame": 1_048_575}, "CPU"),
        ("blender", {"frame": "1;exit"}, "CPU"),
        ("python", {}, "CPU"),
    ],
)
def test_reject_untrusted_parameters(kind, options, gpu):
    with pytest.raises(ValueError):
        renderer.validate(kind, options, gpu)


def test_path_safety(tmp_path):
    src = tmp_path / "src.mp4"
    src.write_text("test")
    link = tmp_path / "link"
    link.symlink_to(src)
    with pytest.raises(ValueError):
        renderer.render("ffmpeg", src, src, {}, "CPU")
    with pytest.raises(ValueError):
        renderer.render("ffmpeg", link, tmp_path / "out.mp4", {}, "CPU")
    with pytest.raises(ValueError):
        renderer.render("ffmpeg", src, link, {}, "CPU")
    assert src.read_text() == "test"


def test_nvenc_no_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(renderer, "_binary", lambda name: name)
    monkeypatch.setattr(renderer, "_run", lambda *args, **kwargs: "NVIDIA L40S\n")
    with pytest.raises(RuntimeError, match="L4"):
        renderer.check("ffmpeg", "L4")
    monkeypatch.setattr(renderer, "_run", lambda *args, **kwargs: "Tesla T4\n")
    renderer._verify_gpu("T4", tmp_path)
    cmd = renderer._ffmpeg("T4", tmp_path / "input.mov", tmp_path / "output.mp4", 720)
    assert "h264_nvenc" in cmd and "libx264" not in cmd
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
    assert cmd[cmd.index("-f") + 1] == "mov"
    assert cmd[cmd.index("-enable_drefs") + 1] == "0"


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg not installed")
def test_playlist_disallowed(tmp_path):
    src = tmp_path / "video.mp4"
    src.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nmissing.ts\n#EXT-X-ENDLIST\n")
    out = tmp_path / "result.mp4"
    with pytest.raises(RuntimeError):
        renderer.render("ffmpeg", src, out, {}, "CPU")
    assert not out.exists()


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="FFmpeg tools missing")
@pytest.mark.parametrize(("size", "expected"), [("128x96", (128, 96)), ("640x960", (480, 720))])
def test_real_video(tmp_path, size, expected):
    src = tmp_path / "输入 文件.mov"
    out = tmp_path / "output.mp4"
    renderer.check("ffmpeg", "CPU")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=s={size}:rate=5",
            "-frames:v",
            "2",
            "-c:v",
            "libx264",
            str(src),
        ],
        check=True,
    )
    renderer.render("ffmpeg", src, out, {"height": 720}, "CPU")
    streams = json.loads(
        subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)])
    )["streams"]
    assert len(streams) == 1
    video = streams[0]
    assert video["codec_name"] == "h264" and int(video["nb_frames"]) == 2
    assert (video["width"], video["height"]) == expected


@pytest.mark.skipif(
    not (shutil.which("blender") or Path(renderer.MAC_BLENDER).exists()), reason="Blender missing"
)
def test_real_blender(tmp_path):
    src = tmp_path / "场景.blend"
    out = tmp_path / "output.png"
    renderer.check("blender", "CPU")
    setup = (
        "import bpy, sys; r=bpy.context.scene.render; r.resolution_x=r.resolution_y=64; "
        "r.resolution_percentage=100; bpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1], check_existing=False)"
    )
    renderer._run(
        [
            renderer._binary("blender"),
            "--background",
            "--factory-startup",
            "--disable-autoexec",
            "--offline-mode",
            "--python-exit-code",
            "1",
            "--python-expr",
            setup,
            "--",
            str(src),
        ],
        tmp_path,
    )
    renderer.render("blender", src, out, {"frame": 1, "samples": 1}, "CPU")
    png = out.read_bytes()
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", png[16:24]) == (64, 64)


@pytest.mark.parametrize(
    "options",
    [
        {"engine": "shell"},
        {"engine": "eevee", "seed": 2},
        {"engine": "workbench", "samples": 56},
        {"width": 128},
        {"height": 256},
        {"width": 8193, "height": 512},
        {"width": 16, "height": 12},
        {"scale": 201},
        {"scale": 0},
        {"seed": -1},
        {"seed": 2**31},
        {"denoise": 1},
        {"transparent": "false"},
        {"camera": ""},
        {"camera": " "},
        {"camera": "\0"},
        {"camera": "A" * 129},
        {"camera": None},
        {"width": 8192, "height": 8192, "scale": 200},
    ],
)
def test_reject_scene_overrides(options):
    with pytest.raises(ValueError):
        renderer.validate("blender", options, "L4")


def test_cuda_selection_and_safe_parameter_transfer(monkeypatch, tmp_path):
    monkeypatch.setattr(renderer, "_binary", lambda name: name)
    opts = {
        "engine": "cycles",
        "samples": 1,
        "frame": 2,
        "camera": '相机 "特殊名字" ; /a',
        "height": 64,
        "width": 128,
        "seed": 2**31 - 1,
        "denoise": True,
        "transparent": False,
        "scale": 50,
    }
    renderer.validate("blender", opts, "T4")
    cmd = renderer._blender("T4", tmp_path / "scene.blend", tmp_path / "out.png", opts)
    assert cmd[cmd.index("--cycles-device") + 1] == "CUDA"
    assert opts["camera"] not in cmd[cmd.index("--python-expr") + 1]
    assert json.loads(cmd[cmd.index("--") + 4]) == opts


@pytest.mark.parametrize(("engine", "samples"), [("workbench", 5), ("eevee", 64)])
def test_graphics_engine_requires_gpu(engine, samples):
    opts = {"engine": engine, "samples": samples}
    renderer.validate("blender", opts, "T4")
    with pytest.raises(ValueError, match="GPU"):
        renderer.validate("blender", opts, "CPU")


@pytest.mark.skipif(
    not (shutil.which("blender") or Path(renderer.MAC_BLENDER).exists()), reason="Blender missing"
)
def test_factory_smoke_and_override(tmp_path, capsys):
    binary = renderer._binary("blender")
    if b"Blender 5.2.4" not in subprocess.check_output([binary, "--version"]):
        pytest.skip("The pinned smoke test requires Blender 5.2.4")
    renderer._execute("blender", None, None, {}, "CPU", smoke=True)
    assert "BLENDER_SMOKE_OK 5.2.4 CPU 64x64" in capsys.readouterr().out
    source, output = tmp_path / "small.blend", tmp_path / "custom.png"
    setup = "import bpy,sys; bpy.context.scene.camera.name='自定义相机'; bpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1])"
    renderer._run(
        [
            binary,
            "--background",
            "--factory-startup",
            "--disable-autoexec",
            "--offline-mode",
            "--python-exit-code",
            "1",
            "--python-expr",
            setup,
            "--",
            str(source),
        ],
        tmp_path,
    )
    opts = {
        "engine": "cycles",
        "samples": 1,
        "frame": 1,
        "camera": "自定义相机",
        "width": 160,
        "height": 96,
        "scale": 50,
        "denoise": False,
        "seed": 123,
        "transparent": True,
    }
    renderer.render("blender", source, output, opts, "CPU")
    data = output.read_bytes()
    assert struct.unpack(">II", data[16:24]) == (80, 48)
    assert data[25] == 6  # PNG color type, truecolor with alpha
    with pytest.raises(RuntimeError, match="相机不存在"):
        renderer.render("blender", source, tmp_path / "bad.png", opts | {"camera": "absent"}, "CPU")


def test_smoke_rejects_incomplete_png(monkeypatch):
    monkeypatch.setattr(renderer, "_binary", lambda name: name)

    def broken(argv, work):
        (work / "result.png").write_bytes(b"PNG" * 24)

    monkeypatch.setattr(renderer, "_run", broken)
    with pytest.raises(RuntimeError, match="PNG"):
        renderer._execute("blender", None, None, {}, "CPU", smoke=True)


def _invoke_embedded_script():
    exec(renderer._BLENDER_SCRIPT, {})  # noqa: S102 - fixed application source, never user input


def _mock_scene(monkeypatch, options):
    scene = SimpleNamespace(
        render=SimpleNamespace(),
        frame_set=lambda n: None,
        eevee=SimpleNamespace(),
        display=SimpleNamespace(),
        cycles=SimpleNamespace(),
    )
    cuda = SimpleNamespace(type="CUDA", name="NVIDIA L4", use=False)
    cpu = SimpleNamespace(type="CPU", name="CPU", use=True)
    prefs = SimpleNamespace(
        devices=[cuda, cpu],
        refresh_devices=lambda: None,
        has_active_device=lambda: cuda.use,
        has_multi_device=lambda: cpu.use,
    )
    preferences = SimpleNamespace(addons={"cycles": SimpleNamespace(preferences=prefs)})
    monkeypatch.setitem(
        sys.modules, "bpy", SimpleNamespace(context=SimpleNamespace(scene=scene, preferences=preferences))
    )
    monkeypatch.setattr(sys, "argv", ["blender", "--", "L4", "", "out.png", json.dumps(options), "normal"])
    return scene, prefs


def test_cuda_no_fallback_or_wrong_model(monkeypatch):
    scene, prefs = _mock_scene(monkeypatch, {"engine": "cycles"})
    _invoke_embedded_script()
    assert scene.cycles.device == "GPU"
    assert prefs.devices[0].use and not prefs.devices[1].use
    prefs.devices[0].name = "NVIDIA L40S"
    with pytest.raises(RuntimeError, match="unavailable"):
        _invoke_embedded_script()
    prefs.devices.pop(0)
    with pytest.raises(RuntimeError, match="unavailable"):
        _invoke_embedded_script()


@pytest.mark.parametrize("engine", ["workbench", "eevee"])
def test_headless_renderer_preflight_verifies_vendor_and_card(monkeypatch, engine):
    scene, _ = _mock_scene(monkeypatch, {"engine": engine, "samples": 8})
    platform = SimpleNamespace(vendor_get=lambda: "Mesa", renderer_get=lambda: "llvmpipe")
    graphics = SimpleNamespace(platform=platform, init=lambda: None)
    monkeypatch.setitem(sys.modules, "gpu", graphics)
    with pytest.raises(RuntimeError, match="NVIDIA L4"):
        _invoke_embedded_script()
    platform.vendor_get = lambda: "NVIDIA Corporation"
    platform.renderer_get = lambda: "NVIDIA L4/PCIe/SSE2"
    _invoke_embedded_script()
    if engine == "workbench":
        assert scene.render.engine == "BLENDER_WORKBENCH"
        assert scene.display.render_aa == "8"
    else:
        assert scene.render.engine == "BLENDER_EEVEE"
        assert scene.eevee.taa_render_samples == 8


@pytest.mark.parametrize(
    ("gpu", "name"),
    [
        ("G4", "NVIDIA RTX PRO 6000 Blackwell Server Edition"),
        ("A100", "NVIDIA A100-SXM4-40GB"),
        ("H100", "NVIDIA H100 80GB HBM3"),
    ],
)
def test_extended_gpu_names(monkeypatch, tmp_path, gpu, name):
    monkeypatch.setattr(renderer, "_binary", lambda s: s)
    monkeypatch.setattr(renderer, "_run", lambda *a, **kw: name)
    renderer._verify_gpu(gpu, tmp_path)
    with pytest.raises(RuntimeError):
        renderer._verify_gpu("T4", tmp_path)
