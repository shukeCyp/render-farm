"""Offline tests. Consume the actual generated Colab cell under an isolated tmpdir."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from farm import personal


class PersonalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.remote = self.base / "content"
        self.remote.mkdir()
        self.source = self.base / "中文 input ; file.MOV"
        self.source.write_bytes(b"abcdefg")
        self.out = self.base / "output.mp4"
        self.args = ["--account", "owner", "--session", "desk", "--gpu", "L4"]
        self.script = self.base / "render.py"
        self.script.write_text(
            """import json, sys
from pathlib import Path
argv = sys.argv[1:]
if "--check" not in argv:
    Path(argv[2]).write_bytes(Path(argv[1]).read_bytes() + json.dumps(argv).encode())
""",
            encoding="utf-8",
        )
        self.run = self.enterContext(patch.object(personal, "run", side_effect=self.fake_cm))
        self.enterContext(patch.object(personal, "REMOTE_BASE", str(self.remote)))
        self.enterContext(patch.object(personal, "RENDERER", self.script))
        self.enterContext(patch.object(personal, "CHUNK", 16))
        self.err = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.corrupt = None
        self.race = False

    def fake_cm(self, cmd, **kwargs):
        op = cmd[2]
        self.assertEqual(cmd[1:5], ["@owner", op, "-s", "desk"])
        self.assertNotIn(str(self.source), kwargs["input"])
        if op == "exec":
            return subprocess.run([sys.executable, "-I", "-"], check=kwargs.pop("check"), **kwargs)
        else:
            self.assertIn(op, {"upload", "download"})
            a, b = map(Path, cmd[5:])
            self.assertFalse(b.exists())
            b.write_bytes(b"wrong" if self.corrupt == op else a.read_bytes())
            if self.race and op == "download":
                self.out.write_text("already exists")
        return CompletedProcess(cmd, 0, "")

    def invoke(self, *extra):
        return personal.main([*self.args, *extra, str(self.source), str(self.out)])

    def test_dry_run(self):
        self.assertEqual(self.invoke("--dry-run"), 0)
        self.run.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assertIn("未连接", self.stdout.getvalue())

    def test_video_roundtrip(self):
        content = b"four-parts-" * 5
        self.source.write_bytes(content)
        self.assertEqual(self.invoke("--height", "720"), 0)
        self.assertEqual(self.source.read_bytes(), content)
        result = self.out.read_bytes()
        self.assertTrue(result.startswith(content))
        options = json.loads(result[len(content) :])
        self.assertEqual(options[0], "ffmpeg")
        self.assertEqual(json.loads(options[4]), {"height": 720})
        self.assertEqual(options[-2:], ["--gpu", "L4"])
        self.assertEqual(list(self.remote.iterdir()), [])
        calls = [call.args[0][2] for call in self.run.call_args_list]
        self.assertEqual(calls[:6], ["exec"] + ["upload"] * 4 + ["exec"])
        self.assertEqual(calls[-2:], ["download", "exec"])

    def test_blender_roundtrip(self):
        self.args[-1] = "T4"
        self.source = self.source.rename(self.base / "scene.blend")
        self.out = self.base / "frame.png"
        self.assertEqual(self.invoke("--frame", "13", "--samples", "64"), 0)
        args = json.loads(self.out.read_bytes()[self.source.stat().st_size :])
        self.assertEqual(args[0], "blender")
        self.assertEqual(json.loads(args[4]), {"frame": 13, "samples": 64})
        self.assertEqual(args[-1], "T4")

    def test_unsafe_account_and_paths_rejected(self):
        for opts in [
            ["--account", "Best"],
            ["--account", "default"],
            ["--session", "../other"],
            ["--account", "a/b"],
            ["--height", "123"],
            ["--gpu", "CPU"],
            ["--samples", "99"],
        ]:
            with self.subTest(opts=opts), self.assertRaises(SystemExit):
                self.invoke(*opts)
        self.out.symlink_to(self.base / "absent")
        with self.assertRaises(SystemExit):
            self.invoke()
        self.run.assert_not_called()

    def test_race_keeps_existing_output(self):
        self.race = True
        self.assertEqual(self.invoke(), 1)
        self.assertEqual(self.out.read_text(), "already exists")

    def test_transfer_integrity(self):
        for direction in ("upload", "download"):
            with self.subTest(direction=direction):
                self.corrupt = direction
                self.assertEqual(self.invoke(), 1)
                self.assertFalse(self.out.exists())
                self.assertIn("校验失败", self.err.getvalue())

    def test_preflight_stops_before_upload(self):
        self.script.write_text("raise SystemExit('missing NVENC')\n")
        self.assertEqual(self.invoke(), 1)
        self.assertIn("missing NVENC", self.err.getvalue())
        self.run.assert_called_once()
        self.assertFalse(self.out.exists())

    def test_project_renderer_preflight_with_no_gpu_commands(self):
        renderer = Path(personal.__file__).with_name("render.py")
        with patch.object(personal, "RENDERER", renderer), patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(self.invoke(), 1)
        self.assertIn("nvidia-smi", self.err.getvalue())
        self.run.assert_called_once()
        self.assertEqual(list(self.remote.iterdir()), [])

    def test_private_cli_error_hidden(self):
        self.run.side_effect = None
        self.run.return_value = CompletedProcess([], 1, "runtime-proxy-token=secret")
        self.assertEqual(self.invoke(), 1)
        self.assertNotIn("secret", self.err.getvalue() + self.stdout.getvalue())
        self.assertIn("cm exec", self.err.getvalue())
