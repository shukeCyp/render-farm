"""Single-job renderer for Windows/Linux native NVIDIA GPUs and local CPU demo.

Only run trusted inputs locally. For shared jobs, run inside a fresh quota-limited,
networkless sandbox with no credentials and only the job's files mounted.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

GIB = 1024**3
MAX_INPUT_BYTES = 32 * GIB
MAX_OUTPUT_BYTES = 32 * GIB
KINDS = ("ffmpeg", "blender")
LOCAL_GPU = "LOCAL"
DEVICES = ("CPU", LOCAL_GPU)
MAC_BLENDER = "/Applications/Blender.app/Contents/MacOS/Blender"
MAX_PIXELS = 8192 * 8192
MAX_SEQUENCE_FRAMES = 5000


def is_sequence(options: dict) -> bool:
    return bool(options.get("all_frames") or options.get("frame_end") is not None)


def is_valid_png(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        size = path.stat().st_size
        if size < 33:
            return False
        with path.open("rb") as f:
            head = f.read(8)
            f.seek(-12, os.SEEK_END)
            tail = f.read(12)
        return head == b"\x89PNG\r\n\x1a\n" and tail[4:] == b"IEND\xaeB\x60\x82"
    except OSError:
        return False


def pack_partial_frames(frames_dir: Path, out_zip: Path) -> dict | None:
    if not frames_dir.is_dir():
        return None
    rendered = sorted(p for p in frames_dir.glob("*.png") if is_valid_png(p))
    if not rendered:
        return None
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for png in rendered:
            zf.write(png, png.name)
    nums = [int(p.stem) for p in rendered if p.stem.isdecimal()]
    return {
        "count": len(rendered),
        "first": min(nums) if nums else None,
        "last": max(nums) if nums else None,
    }


def validate(kind: str, options: dict, gpu: str) -> None:
    if kind not in KINDS or gpu not in DEVICES:
        raise ValueError("只支持 ffmpeg / blender 和 CPU / LOCAL（本机 NVIDIA GPU）")
    if not isinstance(options, dict):
        raise ValueError("渲染参数必须是合法的 JSON 对象")  # noqa: TRY004 - public validation error
    if kind == "ffmpeg":
        limits = {"height": (0, 720, 1080, 2160)}
        allowed = {"height"}
    else:
        engine = options.get("engine", "cycles")
        if engine not in ("cycles", "eevee", "workbench"):
            raise ValueError("不支持的 Blender 渲染引擎")
        if engine != "cycles":
            if gpu == "CPU":
                raise ValueError("Eevee 和 Workbench 需要支持后台图形渲染的 GPU")
            if "seed" in options or "denoise" in options:
                raise ValueError("seed 和 denoise 仅适用于 Cycles")
        if ("width" in options) != ("height" in options):
            raise ValueError("宽度和高度必须同时设置")
        limits = {
            "frame": range(1, 1_048_575),
            "frame_end": range(1, 1_048_575),
            "frame_step": range(1, 101),
            "samples": range(1, 4097),
            "scale": range(1, 201),
            "width": range(16, 8193),
            "height": range(16, 8193),
            "seed": range(2**31),
        }
        if engine == "workbench":
            limits["samples"] = (1, 5, 8, 11, 16, 32)
        for field in ("transparent", "denoise", "all_frames"):
            if field in options and type(options[field]) is not bool:
                raise ValueError(f"{field} 必须是布尔值")
        if options.get("all_frames") and "frame_end" in options:
            raise ValueError("all_frames 与 frame_end 不能同时指定")
        if "frame_step" in options and not is_sequence(options):
            raise ValueError("frame_step 仅适用于多帧连渲（all_frames 或 frame_end）")
        if "camera" in options:
            camera = options["camera"]
            if not isinstance(camera, str) or not camera.strip() or len(camera) > 128 or "\0" in camera:
                raise ValueError("请提供有效的相机对象名，最多 128 字符")
        allowed = set(limits) | {"transparent", "denoise", "all_frames", "engine", "camera"}
    if options.keys() - allowed:
        raise ValueError("渲染参数必须是该任务支持的 JSON 对象")
    for name, valid in limits.items():
        if name in options and (type(options[name]) is not int or options[name] not in valid):
            raise ValueError(f"渲染参数 {name} 超出范围")
    if kind == "blender" and "frame_end" in options:
        start = options.get("frame", 1)
        end = options["frame_end"]
        step = options.get("frame_step", 1)
        if end < start:
            raise ValueError("结束帧不能小于起始帧")
        if ((end - start) // step) + 1 > MAX_SEQUENCE_FRAMES:
            raise ValueError(f"单次连渲最多支持 {MAX_SEQUENCE_FRAMES} 帧")
    if (
        "width" in options
        and options["width"] * options["height"] * options.get("scale", 100) ** 2 > MAX_PIXELS * 10000
    ):
        raise ValueError("缩放后的输出像素数超过上限")


def _version_key(path: Path) -> tuple[int, ...]:
    nums = [int(n) for n in re.findall(r"\d+", path.parent.name)]
    return tuple(nums) if nums else (0,)


def _windows_candidates(name: str) -> list[Path]:
    if name == "blender":
        roots = [
            Path.home() / "render-node" / "blender",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Blender Foundation",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Blender Foundation",
        ]
        found: list[Path] = []
        for root in roots:
            if root.is_dir():
                found.extend(root.glob("Blender*/blender.exe"))
                found.extend(root.glob("blender*/blender.exe"))
        return sorted(set(found), key=_version_key, reverse=True)
    if name == "nvidia-smi":
        sysroot = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        prog = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        return [
            sysroot / "System32" / "nvidia-smi.exe",
            prog / "NVIDIA Corporation" / "NVSMI" / "nvidia-smi.exe",
        ]
    return []


def _binary(name: str) -> str:
    if name == "blender":
        override = os.environ.get("BLENDER_BIN", "").strip()
        if override and os.path.isfile(override):
            return os.path.abspath(override)
    binary = shutil.which(name)
    if not binary and name == "blender" and sys.platform == "darwin" and os.access(MAC_BLENDER, os.X_OK):
        binary = MAC_BLENDER
    if not binary and sys.platform == "win32":
        for candidate in _windows_candidates(name):
            if candidate.is_file():
                binary = str(candidate)
                break
    if not binary:
        raise RuntimeError(f"找不到 {name} 可执行文件")
    return os.path.abspath(binary)


def _no_window_kwargs() -> dict:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def detect_nvidia_gpu(device: int = 0) -> str:
    """Return the local NVIDIA GPU model name for the given device index, or empty string."""
    try:
        smi = _binary("nvidia-smi")
        result = subprocess.run(
            [smi, "--query-gpu=index,name", "--format=csv,noheader"],
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=10,
            **_no_window_kwargs(),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return ""
    for line in result.stdout.splitlines():
        idx, sep, name = line.partition(",")
        if sep and idx.strip() == str(device):
            return name.strip()
    lines = [ln.partition(",")[2].strip() for ln in result.stdout.splitlines() if "," in ln]
    return lines[0] if lines else ""


def _run(argv: list[str], work: Path, *, capture: bool = False) -> str:
    # Keep worker keys, ffmpeg report settings, user addons and preferences out.
    keep = [
        "PATH",
        "LD_LIBRARY_PATH",
        "NVIDIA_DRIVER_CAPABILITIES",
        "NVIDIA_VISIBLE_DEVICES",
        "CUDA_VISIBLE_DEVICES",
        "CUDA_DEVICE_ORDER",
        "FARM_GPU_INDEX",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
    ]
    if sys.platform == "win32":
        keep += [
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "SYSTEMDRIVE",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
            "COMMONPROGRAMFILES",
            "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE",
            "PATHEXT",
            "LOCALAPPDATA",
        ]
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(
        HOME=str(work),
        TMPDIR=str(work),
        TEMP=str(work),
        TMP=str(work),
        LANG="C.UTF-8",
        BLENDER_USER_CONFIG=str(work / "bcfg"),
        BLENDER_USER_SCRIPTS=str(work / "bscr"),
        BLENDER_USER_DATAFILES=str(work / "bdat"),
    )
    if sys.platform == "win32":
        env["USERPROFILE"] = str(work)
    # Persist GPU shader/OptiX caches across jobs on native nodes to avoid recompiling every render.
    cache_root = os.environ.get("FARM_GPU_CACHE", "").strip()
    if cache_root:
        cache_dir = Path(cache_root)
        with contextlib.suppress(OSError):
            cache_dir.mkdir(parents=True, exist_ok=True)
            env["CUDA_CACHE_PATH"] = str(cache_dir / "cuda")
            env["OPTIX_CACHE_PATH"] = str(cache_dir / "optix")
            env["__GL_SHADER_DISK_CACHE_PATH"] = str(cache_dir / "gl")
            env["MESA_SHADER_CACHE_DIR"] = str(cache_dir / "mesa")
    if "--cycles-device" in argv and "CUDA" in argv:
        # The command-line Cycles override uses every visible CUDA device.
        env["CUDA_VISIBLE_DEVICES"] = env.get("CUDA_VISIBLE_DEVICES", "0").split(",")[0]
    elif "CUDA_VISIBLE_DEVICES" in env:
        env["CUDA_VISIBLE_DEVICES"] = env["CUDA_VISIBLE_DEVICES"].split(",")[0]
    # Blender/FFmpeg may put exceptions on stdout/stderr. Retain head (startup/scene info)
    # and tail (crash/traceback) without accumulating a whole production render log in RAM.
    with tempfile.TemporaryFile(dir=work) as log:
        blender = "--python-expr" in argv
        log_output = blender or not capture
        result = subprocess.run(
            argv,
            check=False,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log if log_output else subprocess.PIPE,
            stderr=subprocess.STDOUT if log_output else None,
            text=True,
            errors="replace",
            **_no_window_kwargs(),
        )
        if result.returncode:
            detail = "请查节点日志"
            if log_output:
                total_bytes = log.tell()
                head_limit = 8192
                tail_limit = 49152
                if total_bytes <= head_limit + tail_limit:
                    log.seek(0)
                    raw_out = log.read().decode("utf-8", "replace")
                else:
                    log.seek(0)
                    head_txt = log.read(head_limit).decode("utf-8", "replace")
                    log.seek(max(0, total_bytes - tail_limit))
                    tail_txt = log.read().decode("utf-8", "replace")
                    omitted = total_bytes - head_limit - tail_limit
                    raw_out = (
                        f"{head_txt.rstrip()}\n\n"
                        f"...（中间省略约 {omitted // 1024} KiB 常规渲染进度输出）...\n\n"
                        f"{tail_txt.lstrip()}"
                    )
                lines = raw_out.splitlines()
                detail = (
                    next(
                        (line for line in reversed(lines) if re.match(r"^\w+Error: ", line)),
                        " ".join(lines[-4:]),
                    )
                    or detail
                )
                if raw_out.strip():
                    print(raw_out.strip(), file=sys.stderr, flush=True)
            raise RuntimeError(f"{Path(argv[0]).name} 退出码 {result.returncode}，{detail}")
        return result.stdout or ""


def _verify_gpu(gpu: str, work: Path) -> None:
    if gpu == "CPU":
        return
    names = [
        line.strip()
        for line in _run(
            [_binary("nvidia-smi"), "--query-gpu=name", "--format=csv,noheader"],
            work,
            capture=True,
        ).splitlines()
        if line.strip()
    ]
    raw_idx = os.environ.get("FARM_GPU_INDEX", "").strip()
    if raw_idx:
        if not raw_idx.isdecimal():
            raise RuntimeError(f"无效的 GPU 索引：{raw_idx}")
        idx = int(raw_idx)
    else:
        idx = 0
    if idx >= len(names):
        raise RuntimeError(
            f"未检测到索引为 {idx} 的本机 NVIDIA GPU，请检查驱动与 nvidia-smi"
            if raw_idx
            else "未检测到可用的本机 NVIDIA GPU，请检查驱动与 nvidia-smi"
        )
    selected = names[idx]
    if any(bad in selected.lower() for bad in ("no devices", "failed")):
        raise RuntimeError("未检测到可用的本机 NVIDIA GPU，请检查驱动与 nvidia-smi")


def _ffmpeg(gpu: str, src: Path | None, out: Path, height: int) -> list[str]:
    argv = [_binary("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror"]
    if src is None:
        argv += ["-f", "lavfi", "-i", "color=black:size=256x256:rate=1", "-frames:v", "1"]
    else:
        argv += [
            "-protocol_whitelist",
            "file",
            "-f",
            "mov",
            "-enable_drefs",
            "0",
            "-use_absolute_path",
            "0",
            "-max_pixels",
            str(MAX_PIXELS),
            "-i",
            str(src),
        ]
    bound = f"min(ih,{height})" if height else "ih"
    argv += [
        "-map",
        "0:V:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vf",
        f"scale=-2:'trunc({bound}/2)*2'",
        "-pix_fmt",
        "yuv420p",
    ]
    if gpu == "CPU":
        argv += ["-c:v", "libx264", "-preset", "medium", "-crf", "20"]
    else:
        argv += ["-c:v", "h264_nvenc", "-gpu", "0", "-preset", "p4", "-rc", "vbr", "-cq", "20", "-b:v", "0"]
    return argv + ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-f", "mp4", str(out)]


# Executed with Blender's embedded Python. Never interpolate command-line values.
_BLENDER_SCRIPT = r"""
import bpy, sys, json, os, time

def _log(msg):
    print(f"[FARM] {msg}", flush=True)

target, source, dest, options_json, probe = sys.argv[sys.argv.index("--")+1:][:5]
options = json.loads(options_json)
engine = options.get("engine", "cycles")
app_obj = getattr(bpy, "app", None)
app_ver = getattr(app_obj, "version_string", "unknown")
_log(f"Blender {app_ver} | target={target} | engine={engine} | probe={probe} | options={options_json}")
if probe == "smoke":
    if bpy.app.version != (5, 2, 4):
        raise RuntimeError(f"Blender 5.2.4 required for this preflight (got {app_ver})")
    options = {"width":64, "height":64, "samples":1, "denoise":False}
if source:
    src_size = os.path.getsize(source) if os.path.exists(source) else 0
    _log(f"Opening scene: {os.path.basename(source)} ({src_size / (1024 * 1024):.2f} MiB)")
    opened = bpy.ops.wm.open_mainfile(filepath=source, load_ui=False, use_scripts=False)
    if 'FINISHED' not in opened:
        raise RuntimeError(f"Cannot open scene (result={opened})")
    unpacked = []
    for path in bpy.utils.blend_paths(absolute=True, packed=False):
        norm = path.replace(chr(92), "/")
        if "/datafiles/assets/brushes/essentials_brushes-" not in norm:
            unpacked.append(path)
    if unpacked:
        _log(f"Detected {len(unpacked)} unpacked external resource(s):")
        for item in unpacked[:30]:
            _log(f"  - UNPACKED: {item}")
        if len(unpacked) > 30:
            _log(f"  - ... and {len(unpacked) - 30} more unpacked resource(s)")
        data_obj = getattr(bpy, "data", None)
        linked_libs = [lib.filepath for lib in getattr(data_obj, "libraries", [])]
        if linked_libs:
            _log(f"Linked .blend libraries ({len(linked_libs)}): {', '.join(linked_libs[:10])}")
        preview = ", ".join(os.path.basename(p.replace(chr(92), "/")) or p for p in unpacked[:3])
        raise RuntimeError(
            f"Use File > External Data > Pack Resources before submitting "
            f"(未打包外部资源 {len(unpacked)} 个: {preview})"
        )

scene = bpy.context.scene
settings = scene.render
scene_objs = getattr(scene, "objects", None)
cameras = [obj.name for obj in scene_objs if getattr(obj, "type", None) == "CAMERA"] if scene_objs is not None else []
if source or probe == "smoke":
    data_obj = getattr(bpy, "data", None)
    active_cam = getattr(scene, "camera", None)
    _log(
        f"Scene='{getattr(scene, 'name', '')}' | file_ver={getattr(data_obj, 'version', None)} | "
        f"objects={len(scene_objs) if scene_objs is not None else 0} "
        f"meshes={len(getattr(data_obj, 'meshes', []))} "
        f"materials={len(getattr(data_obj, 'materials', []))} "
        f"images={len(getattr(data_obj, 'images', []))} | "
        f"frames={getattr(scene, 'frame_start', '?')}..{getattr(scene, 'frame_end', '?')} | "
        f"res={getattr(settings, 'resolution_x', '?')}x{getattr(settings, 'resolution_y', '?')}@{getattr(settings, 'resolution_percentage', '?')}% | "
        f"active_camera={getattr(active_cam, 'name', None)} | cameras={cameras[:10]}"
    )
scene.frame_set(options.get("frame", 1))
samples = options.get("samples", 32)
if engine == "cycles":
    settings.engine = "CYCLES"
    if target == "CPU":
        scene.cycles.device = "CPU"
        _log("Cycles compute device: CPU")
    else:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        devices = []
        chosen_backend = ""
        for backend in ("OPTIX", "CUDA"):
            try:
                prefs.compute_device_type = backend
                prefs.refresh_devices()
                found = [d for d in prefs.devices if d.type == backend]
                dev_list = [f"{getattr(d, 'name', '?')}({d.type})" for d in prefs.devices]
                _log(f"Cycles backend probe {backend}: {dev_list}")
                if found:
                    devices = found
                    chosen_backend = backend
                    break
            except Exception as exc:
                _log(f"Cycles backend probe {backend} failed: {exc}")
                continue
        if not devices:
            raise RuntimeError("No NVIDIA OptiX/CUDA GPU available in Blender Cycles")
        idx = int(os.environ.get("FARM_GPU_INDEX", "0"))
        if len(devices) == 1:
            chosen = devices[0]
        elif 0 <= idx < len(devices):
            chosen = devices[idx]
        else:
            raise RuntimeError(f"Requested NVIDIA GPU index {idx} out of range ({len(devices)} found)")
        for d in prefs.devices:
            d.use = (d == chosen)
        if not prefs.has_active_device() or any(d.use and d.type == "CPU" for d in prefs.devices):
            raise RuntimeError("Unable to enable local NVIDIA GPU without CPU fallback")
        scene.cycles.device = "GPU"
        _log(f"Selected Cycles GPU: {getattr(chosen, 'name', 'GPU')} ({chosen_backend}, idx={idx})")
    scene.cycles.samples = samples
    scene.cycles.shading_system = False
    scene.cycles.use_layer_samples = "IGNORE"
    if "denoise" in options:
        scene.cycles.use_denoising = options["denoise"]
        for layer in scene.view_layers:
            if hasattr(layer.cycles, "use_denoising"):
                layer.cycles.use_denoising = options["denoise"]
    if "seed" in options:
        scene.cycles.use_animated_seed = False
        scene.cycles.seed = options["seed"]
else:
    try:
        import gpu
        if hasattr(gpu, "init"):
            gpu.init()
        vendor = gpu.platform.vendor_get()
        renderer = gpu.platform.renderer_get()
        _log(f"Graphics backend: vendor={vendor} renderer={renderer}")
    except Exception as exc:
        raise RuntimeError(f"{engine} requires a working headless GPU graphics context (NVIDIA EGL)") from exc
    if "NVIDIA" not in vendor.upper():
        raise RuntimeError(f"{engine} requires NVIDIA graphics, detected {vendor} {renderer}")
    if engine == "eevee":
        try:
            settings.engine = "BLENDER_EEVEE"
        except TypeError:
            settings.engine = "BLENDER_EEVEE_NEXT"
        scene.eevee.taa_render_samples = samples
    elif engine == "workbench":
        settings.engine = "BLENDER_WORKBENCH"
        scene.display.render_aa = "OFF" if samples == 1 else str(samples)
    else:
        raise RuntimeError("Invalid engine")

if source or probe == "smoke":
    if "camera" in options:
        camera = scene.objects.get(options["camera"])
        if camera is None or camera.type != "CAMERA":
            raise RuntimeError(f"指定相机不存在或不是相机对象: {options['camera']} (可用相机: {cameras[:10]})")
        scene.camera = camera
    if getattr(scene, "camera", None) is None:
        raise RuntimeError(f"场景未设置活动相机 (可用相机: {cameras[:10]})")
    if "width" in options:
        settings.resolution_x = options["width"]
        settings.resolution_y = options["height"]
        settings.resolution_percentage = 100
    if "scale" in options:
        settings.resolution_percentage = options["scale"]
    pixels = settings.resolution_x * settings.resolution_y * (settings.resolution_percentage / 100) ** 2
    if pixels > 8192 * 8192:
        raise RuntimeError(
            f"Render resolution too large ({settings.resolution_x}x{settings.resolution_y} @ {settings.resolution_percentage}%)"
        )
    if "transparent" in options:
        settings.film_transparent = options["transparent"]
    settings.use_compositing = settings.use_sequencer = settings.use_freestyle = False
    settings.use_multiview = settings.use_stamp = False
    settings.image_settings.file_format = "PNG"
    settings.image_settings.color_mode = "RGBA"
    settings.image_settings.color_depth = "8"
    if probe != "smoke" and (options.get("all_frames") or options.get("frame_end") is not None):
        start_f = scene.frame_start if options.get("all_frames") else options.get("frame", 1)
        end_f = scene.frame_end if options.get("all_frames") else options["frame_end"]
        step_f = options.get("frame_step", 1)
        if end_f < start_f:
            raise RuntimeError(f"Invalid scene frame range: {start_f}..{end_f}")
        total_f = ((end_f - start_f) // step_f) + 1
        if total_f > __MAX_SEQUENCE_FRAMES__:
            raise RuntimeError(f"Frame sequence exceeds limit ({total_f} > __MAX_SEQUENCE_FRAMES__)")
        _log(f"Starting sequence render: frames {start_f}..{end_f} step={step_f} (total={total_f}), camera='{scene.camera.name}'")
        os.makedirs(dest, exist_ok=True)
        stop_file = os.environ.get("FARM_STOP_FILE", "")
        for idx, frame_no in enumerate(range(start_f, end_f + 1, step_f), start=1):
            if stop_file and os.path.exists(stop_file):
                _log(f"Partial stop requested before frame {frame_no}; stopping cleanly after {idx - 1}/{total_f} frame(s)")
                break
            t0 = time.monotonic()
            _log(f"Rendering frame {frame_no} ({idx}/{total_f})")
            scene.frame_set(frame_no)
            out_file = os.path.join(dest, f"{frame_no:04d}.png")
            settings.filepath = out_file
            res = bpy.ops.render.render(write_still=True)
            if "FINISHED" not in res:
                raise RuntimeError(f"Render failed at frame {frame_no} (result={res})")
            out_sz = os.path.getsize(out_file) if os.path.exists(out_file) else 0
            _log(f"Finished frame {frame_no} ({idx}/{total_f}) in {time.monotonic() - t0:.1f}s ({out_sz} bytes)")
    else:
        t0 = time.monotonic()
        _log(f"Rendering single frame {getattr(scene, 'frame_current', '?')}, camera='{scene.camera.name}'")
        settings.filepath = dest
        res = bpy.ops.render.render(write_still=True)
        if "FINISHED" not in res:
            raise RuntimeError(f"Render failed (result={res})")
        _log(f"Finished single frame in {time.monotonic() - t0:.1f}s")
""".replace("__MAX_SEQUENCE_FRAMES__", str(MAX_SEQUENCE_FRAMES))


def _blender(gpu: str, src: Path | None, out: Path, options: dict, *, smoke: bool = False) -> list[str]:
    argv = [
        _binary("blender"),
        "--background",
        "--factory-startup",
        "--disable-autoexec",
        "--offline-mode",
        "--python-exit-code",
        "1",
        "--python-expr",
        _BLENDER_SCRIPT,
        "--",
        gpu,
        str(src or ""),
        str(out),
        json.dumps(options),
        "smoke" if smoke else "normal",
    ]
    if options.get("engine", "cycles") == "cycles" and gpu != LOCAL_GPU:
        argv += ["--cycles-device", "CPU" if gpu == "CPU" else "CUDA"]
    return argv


def _execute(
    kind: str, source: Path | None, dest: Path | None, options: dict, gpu: str, *, smoke=False
) -> None:
    validate(kind, options, gpu)
    if smoke and (kind != "blender" or source is not None or options):
        raise ValueError("试渲仅支持 Blender 默认场景")
    parent = dest.parent if dest is not None else None
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        work = Path(directory).resolve()
        _verify_gpu(gpu, work)
        if kind == "ffmpeg":
            out = work / "result.mp4"
            argv = _ffmpeg(gpu, source, out, options.get("height", 0))
            _run(argv, work)
        elif not smoke and is_sequence(options):
            frames_dir = (dest.parent / "_frames") if dest is not None else (work / "frames")
            if frames_dir.exists():
                shutil.rmtree(frames_dir, ignore_errors=True)
            frames_dir.mkdir(parents=True, exist_ok=True)
            stop_file = (dest.parent / ".stop_partial") if dest is not None else None
            prev_stop = os.environ.get("FARM_STOP_FILE")
            try:
                if stop_file is not None:
                    os.environ["FARM_STOP_FILE"] = str(stop_file)
                argv = _blender(gpu, source, frames_dir, options, smoke=False)
                _run(argv, work)
                stopped_early = bool(stop_file and stop_file.exists())
                out = work / "result.zip"
                meta = pack_partial_frames(frames_dir, out)
                if meta is None:
                    raise RuntimeError(
                        "已提前停止，但尚未完成任何可返回的帧（0 帧）" if stopped_early else "未生成任何序列帧 PNG"
                    )
                if stopped_early and dest is not None:
                    (dest.parent / ".partial_meta.json").write_text(
                        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
                    )
            finally:
                if prev_stop is None:
                    os.environ.pop("FARM_STOP_FILE", None)
                else:
                    os.environ["FARM_STOP_FILE"] = prev_stop
                shutil.rmtree(frames_dir, ignore_errors=True)
        else:
            out = work / "result.png"
            argv = _blender(gpu, source, out, options, smoke=smoke)
            _run(argv, work)
        if (dest is not None or smoke) and (out.is_symlink() or not out.is_file() or out.stat().st_size == 0):
            raise RuntimeError("未生成有效产物")
        if smoke:
            with out.open("rb") as png:
                header = png.read(24)
                png.seek(-12, os.SEEK_END)
                trailer = png.read(12)
            if (
                header != b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0@\0\0\0@"
                or trailer != b"\0\0\0\0IEND\xaeB\x60\x82"
            ):
                raise RuntimeError("Blender 未生成完整的 64×64 PNG")
            print(f"BLENDER_SMOKE_OK 5.2.4 {gpu} 64x64")
        if dest is not None:
            out.replace(dest)


def render(kind: str, source: Path, dest: Path, options: dict, gpu: str) -> None:
    source, dest = Path(source), Path(dest)
    if source.is_symlink() or not source.is_file():
        raise ValueError("输入必须是普通文件")
    if dest.is_symlink() or (dest.exists() and (not dest.is_file() or dest.samefile(source))):
        raise ValueError("输出路径无效或与输入相同")
    _execute(kind, source.resolve(), dest.absolute(), options, gpu)


def check(kind: str, gpu: str) -> None:
    """Probe one encoder frame or Blender Cycles device discovery."""
    _execute(kind, None, None, {}, gpu)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream and hasattr(stream, "reconfigure"):
            with contextlib.suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="执行单个受信任务，或检查节点能力")
    parser.add_argument("kind", choices=KINDS)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("dest", type=Path, nargs="?")
    parser.add_argument("--gpu", choices=DEVICES, default="CPU")
    parser.add_argument("--options", type=json.loads, default={})
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="与 blender --check 一起测试 5.2.4 默认场景")
    args = parser.parse_args()
    try:
        if args.smoke and (not args.check or args.source or args.dest):
            parser.error("试渲仅支持 blender --check --smoke，无需输入或输出文件")
        if args.check:
            _execute(args.kind, None, None, args.options, args.gpu, smoke=args.smoke)
        elif args.source and args.dest:
            render(args.kind, args.source, args.dest, args.options, args.gpu)
        else:
            parser.error("请提供输入、输出文件，或使用 --check")
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
