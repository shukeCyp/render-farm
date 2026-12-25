"""Simulate Colab's kernel, GPU inventory and Blender release entirely offline."""

import contextlib
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from farm import personal, prepare

CHECK = """
import os, shutil, sys
if sys.argv[1] == 'blender' and not shutil.which('blender'):
    raise SystemExit('missing Blender')
if sys.argv[1] == 'ffmpeg' and not shutil.which('ffmpeg'):
    raise SystemExit('missing NVENC')
"""


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tools = self.root / "bin"
        self.tools.mkdir()
        self.executable("nvidia-smi", "NVIDIA L4")
        self.enterContext(patch.dict(os.environ, {"PATH": str(self.tools)}))
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.enterContext(patch("platform.machine", return_value="x86_64"))
        stream = io.BytesIO()
        member = tarfile.TarInfo("blender-5.2.4-linux-x64/blender")
        member.mode = 0o755
        with tarfile.open(fileobj=stream, mode="w:xz") as archive:
            archive.addfile(member)
        self.payload = stream.getvalue()
        self.sha = hashlib.sha256(self.payload).hexdigest()
        self.download = self.enterContext(
            patch("urllib.request.urlopen", return_value=io.BytesIO(self.payload))
        )
        self.args = ["--account", "main", "--session", "desk", "--gpu", "L4"]
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def executable(self, name, message="ok"):
        path = self.tools / name
        path.write_text(f"#!/bin/sh\necho '{message}'\n")
        path.chmod(0o700)

    def prepare(self, gpu="L4", renderer=CHECK, sha=None):
        return prepare._prepare(str(self.root), gpu, renderer, prepare.ARCHIVE_URL, sha or self.sha)

    def test_install_and_reuse_when_nvenc_missing(self):
        result = self.prepare()
        self.assertEqual(result["ffmpeg"], "missing NVENC")
        self.assertFalse(result["blender"])
        self.assertTrue((Path(result["installed"]) / "blender").is_file())
        self.assertFalse(self.prepare()["blender"])
        self.download.assert_called_once_with(prepare.ARCHIVE_URL, timeout=90)
        self.assertTrue(os.environ["PATH"].endswith(os.pathsep + str(self.tools)))

    def test_wrong_device_aborts(self):
        self.assertIn("不匹配", self.prepare(gpu="T4")["error"])
        self.download.assert_not_called()

    def test_hash_failure_preserves_ffmpeg(self):
        self.executable("ffmpeg")
        result = self.prepare(sha="incorrect")
        self.assertEqual(result["ffmpeg"], "")
        self.assertIn("SHA-256", result["blender"])
        self.assertEqual(os.environ["PATH"], str(self.tools))
        self.assertEqual(list(self.root.iterdir()), [self.tools])

    def test_broken_new_installation_removed(self):
        self.executable("ffmpeg")
        result = self.prepare(
            renderer=CHECK + "\nif sys.argv[1] == 'blender': raise SystemExit('missing CUDA')"
        )
        self.assertIn("missing CUDA", result["blender"])
        self.assertEqual(os.environ["PATH"], str(self.tools))
        self.assertEqual(list(self.root.iterdir()), [self.tools])

    def test_existing_renderers_skip_download(self):
        self.executable("ffmpeg")
        self.executable("blender")
        self.assertEqual(self.prepare(), {"ffmpeg": "", "blender": ""})
        self.download.assert_not_called()
        self.assertEqual(os.environ["PATH"], str(self.tools))

    def test_dry_run_and_invalid_alias(self):
        with patch.object(personal, "run") as cm:
            self.assertEqual(prepare.main([*self.args, "--dry-run"]), 0)
            with self.assertRaises(SystemExit):
                prepare.main([*self.args, "--account", "best"])
            cm.assert_not_called()
        self.download.assert_not_called()

    def test_full_command_with_real_preflight_and_wrong_gpu(self):
        def fake_cm(cmd, **kwargs):
            self.assertEqual(cmd[1:5], ["@main", "exec", "-s", "desk"])
            return subprocess.run([sys.executable, "-I", "-"], check=kwargs.pop("check"), **kwargs)

        with patch.object(personal, "run", side_effect=fake_cm):
            self.assertEqual(prepare.main([*self.args, "--gpu", "T4"]), 1)
        self.assertIn("不匹配", self.err.getvalue())

    def test_partial_or_no_availability(self):
        bad = {"ffmpeg": "no encoder", "blender": "no CUDA"}
        with patch.object(personal, "_exec_cell", return_value=bad):
            self.assertEqual(prepare.main(self.args), 1)
            bad["ffmpeg"] = ""
            self.assertEqual(prepare.main(self.args), 0)
        self.assertIn("已有一个引擎可用", self.stdout.getvalue())

    def test_blender_only_skips_nvenc_and_reuses(self):
        renderer = (
            CHECK
            + """
assert sys.argv[1]=='blender' and '--smoke' in sys.argv
print('BLENDER_SMOKE_OK 5.2.4 L4 64x64')
"""
        )
        self.executable("blender")
        result = prepare._prepare(str(self.root), "L4", renderer, prepare.ARCHIVE_URL, self.sha, True)
        self.assertEqual(result, {"blender": "", "probe": "BLENDER_SMOKE_OK 5.2.4 L4 64x64"})
        self.download.assert_not_called()
        with patch.object(personal, "_exec_cell", return_value=result):
            self.assertEqual(prepare.main([*self.args, "--blender-only"]), 0)
        self.assertIn("Blender 5.2.4 · Cycles CUDA · L4 · 64×64 PNG 单采样试渲通过。", self.stdout.getvalue())
        self.assertNotIn("NVENC", self.stdout.getvalue())

    def test_blender_only_reinstall_and_missing_graphics_dependencies(self):
        renderer = (
            CHECK
            + """
assert sys.argv[1]=='blender' and '--smoke' in sys.argv
if 'render-blender-' not in shutil.which('blender'):
    raise SystemExit("unsupported Blender")
print('BLENDER_SMOKE_OK 5.2.4 L4 64x64')
"""
        )
        self.executable("blender")
        self.executable(
            "ldd", "libX11.so.6 => not found\nlibXxf86vm.so.1 => not found\nforeign-name => not found"
        )
        record = self.root / "packages.txt"
        helper = self.tools / "apt-get"
        helper.write_text(f'#!/bin/sh\necho "$@" >> "{record}"\n')
        helper.chmod(0o700)
        with patch("os.geteuid", return_value=0):
            result = prepare._prepare(str(self.root), "L4", renderer, prepare.ARCHIVE_URL, self.sha, True)
        self.download.assert_called_once()
        self.assertEqual(result["blender"], "")
        self.assertEqual(result["dependencies"], ["libx11-6", "libxxf86vm1"])
        self.assertNotIn("foreign-name", record.read_text())
        self.assertIn("libx11-6 libxxf86vm1", record.read_text())
        self.assertIn("render-blender-", result["installed"])

    def test_blender_only_rejects_cpu_or_missing_smoke_receipt(self):
        renderer = CHECK + "\nprint('BLENDER_SMOKE_OK 5.2.4 CPU 64x64')\n"
        result = prepare._prepare(str(self.root), "L4", renderer, prepare.ARCHIVE_URL, self.sha, True)
        self.assertIn("试渲成功回执", result["blender"])
        self.assertNotIn("probe", result)
        self.assertEqual(os.environ["PATH"], str(self.tools))
        for response in (result, {"blender": "", "ffmpeg": ""}, {"probe": "BLENDER_SMOKE_OK 5.2.4 T4 64x64"}):
            with patch.object(personal, "_exec_cell", return_value=response):
                self.assertEqual(prepare.main([*self.args, "--blender-only"]), 1)
        self.assertNotIn("试渲通过", self.stdout.getvalue())

    def test_blender_only_dry_run_is_local(self):
        with patch.object(personal, "run") as cm:
            self.assertEqual(prepare.main([*self.args, "--dry-run", "--blender-only"]), 0)
            cm.assert_not_called()
        self.download.assert_not_called()
        self.assertNotIn("试渲通过", self.stdout.getvalue())
