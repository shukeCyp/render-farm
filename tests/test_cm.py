"""All Colab and launcher interactions are mocked. Safe to run offline."""

import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from farm import cm


def sample_account(**overrides):
    return {
        "ok": True,
        "alias": "private-alias",
        "email": "private@example.invalid",
        "note": "private-note",
        "balance": 13.25,
        "rate_hourly": 1.5,
        "eligible_gpus": ["T4", "L4", "t4"],
        "assignments_count": 2,
        "assignments": [{"accelerator": "L4", "endpoint": "private-endpoint", "session_name": "private-run"}],
        **overrides,
    }


class CMTest(unittest.TestCase):
    def setUp(self):
        self.which = self.enterContext(patch.object(cm.shutil, "which", return_value="/bin/cm"))
        self.run = self.enterContext(patch.object(cm.subprocess, "run"))
        self.execute = self.enterContext(patch.object(cm.os, "execv", side_effect=SystemExit(42)))

    def test_report_whitelists_only_aggregates(self):
        data = {
            "summary": {"private": "private-summary"},
            "accounts": [
                sample_account(),
                sample_account(
                    eligible_gpus=["L4", "private-gpu"],
                    assignments_count=1,
                    assignments=[{"accelerator": "private-device"}],
                ),
                sample_account(ok=False, error="private-error"),
            ],
        }
        self.run.return_value.stdout = json.dumps(data).encode()
        output = io.StringIO()
        with patch.object(cm.sys, "argv", ["farm.cm", "report"]), contextlib.redirect_stdout(output):
            self.assertEqual(cm.main(), 0)
        self.assertEqual(
            json.loads(output.getvalue()),
            {
                "accounts_total": 3,
                "accounts_ok": 2,
                "total_balance": 26.5,
                "total_rate_hourly": 3.0,
                "total_active_assignments": 3,
                "eligible_gpu_accounts": {"L4": 2, "T4": 1, "OTHER": 1},
                "active_by_accelerator": {"L4": 1, "OTHER": 1, "UNKNOWN": 1},
            },
        )
        self.run.assert_called_once_with(
            ["/bin/cm", "usage", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=90,
        )
        self.execute.assert_not_called()

    def test_empty_registry(self):
        self.run.return_value.stdout = b'{"accounts":[]}'
        self.assertEqual(cm.summary()["accounts_total"], 0)

    def test_bad_data_does_not_print_raw_text(self):
        for raw in (
            b"private",
            b'{"accounts":{}}',
            json.dumps({"accounts": [sample_account(balance="private")]}),
            json.dumps({"accounts": [sample_account(balance=float("inf"))]}),
        ):
            self.run.return_value.stdout = raw
            with self.assertRaises(cm.CMError) as exc:
                cm.summary()
            self.assertNotIn("private", str(exc.exception))

    def test_command_failures_are_redacted(self):
        for reason in (
            subprocess.CalledProcessError(1, "private", stderr=b"private"),
            subprocess.TimeoutExpired("private", 90, output=b"private"),
            OSError("private"),
        ):
            self.run.side_effect = reason
            with self.assertRaises(cm.CMError) as exc:
                cm.summary()
            self.assertNotIn("private", str(exc.exception))

    def test_missing_executable(self):
        self.which.return_value = None
        with self.assertRaises(cm.CMError):
            cm.summary()
        self.run.assert_not_called()

    def test_passthrough_preserves_argv_and_exit(self):
        args = ["auth", "note", "work", "two words; $USER"]
        with patch.object(cm.sys, "argv", ["farm.cm", *args]), self.assertRaises(SystemExit) as exc:
            cm.main()
        self.assertEqual(exc.exception.code, 42)
        self.execute.assert_called_once_with("/bin/cm", ["/bin/cm", *args])
        self.run.assert_not_called()

    def test_report_rejects_extra_args_without_query(self):
        with (
            patch.object(cm.sys, "argv", ["farm.cm", "report", "--all"]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cm.main(), 2)
        self.run.assert_not_called()
        self.execute.assert_not_called()
