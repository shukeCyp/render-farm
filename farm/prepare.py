"""Prepare one existing personal Colab session. No HTTP routes or background jobs."""

import argparse
import inspect
import sys
import uuid

from . import personal

VERSION = "5.2.4"
ARCHIVE_URL = f"https://download.blender.org/release/Blender5.2/blender-{VERSION}-linux-x64.tar.xz"
SHA256 = "2fd14c50987426897ba60237ee996edf2b4151f4b1a72a460ca20be58c1d2d86"


def _prepare(base, gpu, renderer, url, sha256, blender_only=False):
    """Runs inside the active kernel. Only a verified, working installation changes PATH."""
    import hashlib
    import http.client
    import os
    import platform
    import re
    import shutil
    import subprocess
    import sys
    import tarfile
    import tempfile
    import urllib.request
    from pathlib import Path

    probe = f"BLENDER_SMOKE_OK 5.2.4 {gpu} 64x64"

    def check(kind, path):
        cmd = [sys.executable, "-I", "-", kind, "--check", "--gpu", gpu]
        if blender_only:
            cmd.append("--smoke")
        try:
            p = subprocess.run(
                cmd,
                input=renderer,
                env={**os.environ, "PATH": path},
                capture_output=True,
                check=False,
                timeout=360 if blender_only else 150,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        if p.returncode:
            return (p.stdout + p.stderr)[-700:].strip() or f"退出码 {p.returncode}"
        if blender_only and probe not in p.stdout.splitlines():
            return "没有收到指定 GPU 的 Blender 5.2.4 试渲成功回执"
        return ""

    def graphics_dependencies(binary):
        # Only inspect the verified official archive, and never install a name from its output.
        packages = {
            "libX11.so.6": "libx11-6",
            "libXxf86vm.so.1": "libxxf86vm1",
            "libXi.so.6": "libxi6",
            "libXfixes.so.3": "libxfixes3",
            "libxkbcommon.so.0": "libxkbcommon0",
            "libXrender.so.1": "libxrender1",
            "libSM.so.6": "libsm6",
            "libGL.so.1": "libgl1",
            "libEGL.so.1": "libegl1",
            "libXext.so.6": "libxext6",
            "libgomp.so.1": "libgomp1",
            "libdbus-1.so.3": "libdbus-1-3",
            "libfontconfig.so.1": "libfontconfig1",
            "libwayland-client.so.0": "libwayland-client0",
            "libXrandr.so.2": "libxrandr2",
            "libXinerama.so.1": "libxinerama1",
            "libXcursor.so.1": "libxcursor1",
        }
        if not shutil.which("ldd"):
            return
        ldd = subprocess.run(["ldd", str(binary)], capture_output=True, text=True, timeout=30, check=False)
        missing = sorted(
            {
                packages[lib]
                for lib in re.findall(r"(?m)^\s*(\S+)\s*=>\s*not found", ldd.stdout)
                if lib in packages
            }
        )
        if not missing:
            return
        if os.geteuid() != 0 or not shutil.which("apt-get"):
            raise RuntimeError("缺少系统依赖，请在远端安装 " + " ".join(missing))
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        for args in (
            ["update"],
            ["install", "--no-install-recommends", "--no-upgrade", "--no-remove", "-y", *missing],
        ):
            p = subprocess.run(
                ["apt-get", "-q", *args], capture_output=True, check=False, timeout=180, text=True, env=env
            )
            if p.returncode:
                raise RuntimeError("无法安装远端依赖 " + " ".join(missing) + "。" + p.stderr[-300:])
        result["dependencies"] = missing

    def install():
        if platform.system() != "Linux" or platform.machine() != "x86_64":
            raise RuntimeError("自动安装仅支持 Linux x86_64")
        if not hasattr(tarfile, "data_filter"):
            raise RuntimeError("当前 Python 缺少安全解包支持，请更新运行时")
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            archive = Path(tmp) / "blender.tar.xz"
            digest = hashlib.sha256()
            with urllib.request.urlopen(url, timeout=90) as response, archive.open("xb") as file:
                while part := response.read(1024 * 1024):
                    file.write(part)
                    digest.update(part)
            if digest.hexdigest() != sha256:
                raise RuntimeError("Blender 安装包 SHA-256 不匹配，已停止安装")
            with tarfile.open(archive, "r:xz") as package:
                package.extractall(path=tmp, filter="data")
            extracted = Path(tmp) / url.rsplit("/", 1)[-1].removesuffix(".tar.xz")
            if not os.access(extracted / "blender", os.X_OK):
                raise RuntimeError("安装包缺少 Blender 可执行文件")
            # The destination is inside a fresh private directory on the same filesystem.
            parent = Path(tempfile.mkdtemp(prefix="render-blender-", dir=base))
            target = parent / extracted.name
            installed = False
            try:
                extracted.rename(target)
                # Do not shadow other tools bundled in the Blender archive.
                (parent / "blender").symlink_to(target / "blender")
                path = str(parent) + os.pathsep + original
                if blender_only:
                    graphics_dependencies(target / "blender")
                error = check("blender", path)
                if error:
                    raise RuntimeError(error)
                os.environ["PATH"] = path
                installed = True
                return str(target)
            finally:
                if not installed:
                    shutil.rmtree(parent)

    try:
        names = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"nvidia-smi 不可用，请检查会话的 GPU 配置。{exc}"}
    if not names or not re.search(
        r"\b(?:G4|RTX\s+PRO\s+6000\s+Blackwell)\b" if gpu == "G4" else rf"\b{gpu}\b", names[0], re.IGNORECASE
    ):
        return {"error": f"首张可见显卡与 {gpu} 不匹配，未安装软件。"}

    original = os.environ.get("PATH", os.defpath)
    result = {} if blender_only else {"ffmpeg": check("ffmpeg", original)}
    result["blender"] = check("blender", original)
    if result["blender"]:
        try:
            result["installed"] = install()
            result["blender"] = ""
        except (
            OSError,
            ValueError,
            RuntimeError,
            tarfile.TarError,
            subprocess.SubprocessError,
            EOFError,
            http.client.HTTPException,
        ) as exc:
            result["blender"] = f"原环境检查失败，安装或验证 Blender 失败。{exc}"
    if blender_only and not result["blender"]:
        result["probe"] = probe
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="预检个人 Colab 会话的 FFmpeg 和 Blender，按需安装 Blender。"
    )
    parser.add_argument(
        "--blender-only", action="store_true", help="仅预备 Blender 5.2.4，要求指定的 CUDA 卡通过 64×64 试渲"
    )
    args = personal._session_arguments(parser, argv)
    checks = (
        "检查 Cycles CUDA，按需补齐图形库并试渲默认小图" if args.blender_only else "检查 NVENC 与 Cycles CUDA"
    )
    print(f"cm @{args.account} · {args.session} · {args.gpu} · {checks}。", flush=True)
    print(f"必要时在远端 /content 安装 Blender {VERSION}，校验 SHA-256。", flush=True)
    if args.dry_run:
        print(f"离线预演，未连接 Colab，未下载文件。\n{ARCHIVE_URL}\n{SHA256}")
        return 0
    try:
        marker = f"PREPARED_{uuid.uuid4().hex}="
        renderer = personal.RENDERER.read_text(encoding="utf-8")
        params = (personal.REMOTE_BASE, args.gpu, renderer, ARCHIVE_URL, SHA256, args.blender_only)
        code = (
            inspect.getsource(_prepare)
            + f"\nimport json\nprint({marker!r} + json.dumps(_prepare(*{params!r})))"
        )
        result = personal._exec_cell(args, code, marker, 1800)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"准备失败。{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("本地已中断，远端可能仍在运行。", file=sys.stderr)
        return 130
    if result.get("dependencies"):
        print("远端新增图形依赖 " + " ".join(result["dependencies"]))
    if result.get("installed"):
        print(f"Blender 已安装在 {result['installed']}，已加入本次内核的 PATH。")
    if args.blender_only:
        if result.get("blender") or result.get("probe") != f"BLENDER_SMOKE_OK {VERSION} {args.gpu} 64x64":
            print("Blender 准备失败。" + (result.get("blender") or "缺少试渲回执"), file=sys.stderr)
            return 1
        print(f"Blender {VERSION} · Cycles CUDA · {args.gpu} · 64×64 PNG 单采样试渲通过。")
        return 0
    for key, title in (("ffmpeg", "FFmpeg NVENC"), ("blender", "Blender Cycles CUDA")):
        print(f"{title} {'不可用。' + result[key] if result[key] else '可用'}")
    if result["ffmpeg"] and result["blender"]:
        return 1
    if result["ffmpeg"] or result["blender"]:
        print("已有一个引擎可用，可继续提交该类型的个人任务。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
