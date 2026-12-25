"""Run one operator-selected file on the operator's existing Colab session."""

import argparse
import hashlib
import inspect
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from subprocess import PIPE, STDOUT, run

from .diagnostics import diagnose, kernel_environment
from .render import GPU_TYPES, is_sequence

CHUNK = 24 * 1024 * 1024
REMOTE_BASE = "/content"
RENDERER = Path(__file__).with_name("render.py")


def _remote(job: dict, action: str, data: str):
    """Sent as a single cell. Only generated remote names enter the kernel."""
    import hashlib
    import json
    import subprocess
    import sys
    from pathlib import Path

    root = Path(job["root"])
    source, result = root / job["source"], root / job["result"]
    script = root / "render.py"
    size = job["chunk"]

    def execute(*args):
        cmd = [sys.executable, "-I", str(script), job["kind"], *args, "--gpu", job["gpu"]]
        logfile = root / "render.log"
        with logfile.open("x+b") as log:
            p = subprocess.run(cmd, check=False, cwd=root, stdout=log, stderr=subprocess.STDOUT)
            if p.returncode:
                log.seek(max(0, log.tell() - 1500))
                lines = log.read().decode("utf-8", "replace").splitlines()
                detail = lines[-1] if lines else f"render.py 退出码 {p.returncode}"
                if action == "check":
                    raise RuntimeError("\n".join(lines) or detail)
                raise RuntimeError(f"{detail}。远端日志 {logfile}")
        logfile.unlink()

    def work():
        if action == "check":
            root.mkdir(mode=0o700)
            with script.open("x", encoding="utf-8") as f:
                f.write(data)
            try:
                execute("--check", "--options", json.dumps(job["options"]))
            except (OSError, RuntimeError):
                (root / "render.log").unlink(missing_ok=True)
                script.unlink()
                root.rmdir()
                raise
        elif action == "render":
            digest = hashlib.sha256()
            with source.open("xb") as dest:
                for i in range(job["count"]):
                    part = root / f"in-{i}.bin"
                    buf = part.read_bytes()
                    digest.update(buf)
                    dest.write(buf)
                    part.unlink()
            if digest.hexdigest() != data:
                raise RuntimeError("上传文件校验失败")
            execute(str(source), str(result), "--options", json.dumps(job["options"]))
            digest = hashlib.sha256()
            count = 0
            with result.open("rb") as f:
                while buf := f.read(size):
                    digest.update(buf)
                    with (root / f"out-{count}.bin").open("xb") as part:
                        part.write(buf)
                    count += 1
            if not count:
                raise RuntimeError("渲染结果为空")
            return {"count": count, "sha256": digest.hexdigest()}
        elif action == "clean":
            # Remove only files created by this run, never recursively delete a directory.
            for i in range(int(data)):
                (root / f"out-{i}.bin").unlink()
            for path in (source, script, result):
                path.unlink()
            root.rmdir()
        return {}

    try:
        response = work()
    except (OSError, RuntimeError, ValueError) as exc:
        response = {"error": str(exc) or type(exc).__name__}
    print(job["marker"] + json.dumps(response))


def _invoke(args, op, *params, code=""):
    cm = shutil.which("cm") or str(Path.home() / ".local/bin/cm")
    cmd = [cm, f"@{args.account}", op, "-s", args.session, *map(str, params)]
    # CLI errors may contain private account data or a runtime URL. Never echo them.
    p = run(
        cmd,
        env=kernel_environment(),
        check=False,
        input=code,
        stdout=PIPE,
        stderr=STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    if p.returncode:
        error = diagnose(p.stdout, "内核命令失败")
        raise RuntimeError(f"cm {op} 失败（退出码 {p.returncode}）。{error}")
    return p.stdout


def _exec_cell(args, cell, marker, seconds):
    # Keep temporary variables out of the operator's persistent notebook namespace.
    stdout = _invoke(args, "exec", "--timeout", seconds, code=f"exec({cell!r}, {{}})\n")
    for line in stdout.splitlines():
        if line.startswith(marker):
            response = json.loads(line.removeprefix(marker))
            if "error" in response:
                raise RuntimeError(response["error"])
            return response
    raise RuntimeError("未收到 Colab 任务回执，请先检查会话状态，避免重复渲染。")


def _cell(args, job, action, data=""):
    cell = inspect.getsource(_remote) + f"\n_remote({job!r}, {action!r}, {data!r})"
    return _exec_cell(args, cell, job["marker"], 43200 if action == "render" else 180)


def _render(args, job):
    print(f"远端工作目录 {job['root']}。正在预检 GPU 和渲染环境…", flush=True)
    _cell(args, job, "check", RENDERER.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        part = Path(tmp) / "chunk.bin"
        digest = hashlib.sha256()
        with args.input.open("rb") as source:
            for i in range(job["count"]):
                print(f"上传 {i + 1}/{job['count']}", flush=True)
                buf = source.read(CHUNK)
                if not buf:
                    raise RuntimeError("上传时输入文件大小发生变化")
                digest.update(buf)
                part.write_bytes(buf)
                _invoke(args, "upload", part, f"{job['root']}/in-{i}.bin")
            if source.read(1):
                raise RuntimeError("上传时输入文件大小发生变化")
        print("渲染中…", flush=True)
        info = _cell(args, job, "render", digest.hexdigest())
        digest = hashlib.sha256()
        staged = Path(tmp) / job["result"]
        with staged.open("xb") as dest:
            for i in range(info["count"]):
                print(f"下载 {i + 1}/{info['count']}", flush=True)
                part.unlink()
                _invoke(args, "download", f"{job['root']}/out-{i}.bin", part)
                buf = part.read_bytes()
                digest.update(buf)
                dest.write(buf)
        if digest.hexdigest() != info["sha256"] or not staged.stat().st_size:
            raise RuntimeError("下载文件校验失败，远端保留原始结果")
        # Publish atomically and exclusively, even if another task created the path meanwhile.
        os.link(staged, args.output)
    print(f"已保存 {args.output}")
    try:
        _cell(args, job, "clean", str(info["count"]))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"远端临时文件可能未清理，请检查 {job['root']}。{exc}", file=sys.stderr)


def _session_arguments(parser, argv):
    parser.add_argument("--account", required=True, help="本人 cm 账号的固定别名")
    parser.add_argument("--session", required=True, help="已开机的会话名")
    parser.add_argument("--gpu", required=True, choices=GPU_TYPES)
    parser.add_argument("--dry-run", action="store_true", help="只检查本地参数，不调用 cm")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,31}", args.account) or args.account.lower() in {
        "best",
        "auto",
        "default",
        "all",
    }:
        parser.error("请指定固定的 cm 账号别名")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", args.session):
        parser.error("请指定有效的会话名")
    return args


def main(argv=None):
    parser = argparse.ArgumentParser(description="仅渲染本人选定的一个文件，使用已有 cm 会话。")
    parser.add_argument("--frame", type=int, default=1)
    parser.add_argument("--frame-end", type=int)
    parser.add_argument("--frame-step", type=int)
    parser.add_argument("--all-frames", action=argparse.BooleanOptionalAction)
    parser.add_argument("--samples", type=int, default=32)
    parser.add_argument("--height", type=int)
    parser.add_argument("--width", type=int)
    parser.add_argument("--scale", type=int)
    parser.add_argument("--camera")
    parser.add_argument("--seed", type=int)
    parser.add_argument("--engine", choices=["cycles", "eevee", "workbench"])
    parser.add_argument("--denoise", action=argparse.BooleanOptionalAction)
    parser.add_argument("--transparent", action=argparse.BooleanOptionalAction)
    parser.add_argument("input", type=Path, metavar="INPUT")
    parser.add_argument("output", type=Path, metavar="OUTPUT")
    args = _session_arguments(parser, argv)
    suffix = args.input.suffix.lower()
    if suffix not in {".mp4", ".mov", ".blend"} or not args.input.is_file() or args.input.is_symlink():
        parser.error("输入必须是本机的普通 .mp4、.mov 或 .blend 文件")
    length = args.input.stat().st_size
    if not length:
        parser.error("输入文件为空")
    from .render import validate

    optional = {
        k: v
        for k, v in vars(args).items()
        if k
        in {
            "width",
            "scale",
            "denoise",
            "transparent",
            "engine",
            "seed",
            "camera",
            "frame_end",
            "frame_step",
            "all_frames",
        }
        and v is not None
    }
    if suffix == ".blend":
        options = {"frame": args.frame, "samples": args.samples, **optional}
        if args.height is not None:
            options["height"] = args.height
        kind, output = "blender", (".zip" if is_sequence(options) else ".png")
    else:
        if args.frame != 1 or args.samples != 32 or optional:
            parser.error("视频转码仅支持 --height")
        kind, output, options = "ffmpeg", ".mp4", {"height": args.height or 0}
    try:
        validate(kind, options, args.gpu)
    except ValueError as exc:
        parser.error(str(exc))
    if (
        args.output.suffix.lower() != output
        or not args.output.parent.is_dir()
        or os.path.lexists(args.output)
    ):
        parser.error(f"输出必须是已有目录下未被占用的 {output} 路径")
    uid = uuid.uuid4().hex
    job = {
        "root": f"{REMOTE_BASE}/render-{uid}",
        "marker": f"RESULT_{uid}=",
        "source": "input" + suffix,
        "result": "output" + output,
        "gpu": args.gpu,
        "kind": kind,
        "options": options,
        "chunk": CHUNK,
        "count": (length + CHUNK - 1) // CHUNK,
    }
    if args.dry_run:
        print(f"离线预演 · cm @{args.account} · {args.session} · {args.gpu} · {kind} {options}")
        print(f"{args.input} → {args.output}，{length} 字节，计划上传 {job['count']} 片。未连接 Colab。")
        return 0
    try:
        _render(args, job)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"任务失败。{exc}\n请检查上面的工作目录及 docs/PERSONAL.md。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("本地已中断。远端可能仍在运行，请检查会话。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
