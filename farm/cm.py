"""Local admin CLI for colab-manager. Never dispatch HTTP arguments here."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path


class CMError(RuntimeError):
    """A local diagnostic that never includes raw cm account data."""


def _executable() -> str:
    # A Finder-launched terminal may not have uv's bin directory in PATH.
    path = shutil.which("cm") or shutil.which(str(Path.home() / ".local/bin/cm"))
    if not path:
        raise CMError("找不到 colab-manager 的 cm 命令，请检查安装和 PATH。")
    return path


def _accelerator(name: str) -> str:
    # Never copy an unfamiliar label (potentially an identifier) into the report.
    name = name.upper()
    return name if name in {"CPU", "T4", "L4", "G4", "A100", "H100", "V5E1", "V6E1"} else "OTHER"


def _cu(value: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError
    return float(value)


def _aggregate(payload: dict) -> dict:
    accounts = payload["accounts"]
    if not isinstance(accounts, list):
        raise TypeError
    healthy = 0
    active = 0
    balance = rate = 0.0
    eligible: Counter[str] = Counter()
    devices: Counter[str] = Counter()
    for account in accounts:
        if account["ok"] is False:
            continue
        if account["ok"] is not True:
            raise ValueError
        healthy += 1
        balance += _cu(account["balance"])
        rate += _cu(account["rate_hourly"])
        gpus = account["eligible_gpus"]
        sessions = account["assignments"]
        count = account["assignments_count"]
        if not isinstance(gpus, list) or not isinstance(sessions, list):
            raise TypeError
        if type(count) is not int or count < 0:
            raise ValueError
        eligible.update({_accelerator(name) for name in gpus})
        devices.update(_accelerator(session["accelerator"]) for session in sessions)
        # cm can report a count while per-session details are unavailable.
        active += max(count, len(sessions))
        if count > len(sessions):
            devices["UNKNOWN"] += count - len(sessions)
    return {
        "accounts_total": len(accounts),
        "accounts_ok": healthy,
        "total_balance": round(_cu(balance), 4),
        "total_rate_hourly": round(_cu(rate), 4),
        "total_active_assignments": active,
        "eligible_gpu_accounts": dict(sorted(eligible.items())),
        "active_by_accelerator": dict(sorted(devices.items())),
    }


def summary() -> dict:
    """Run a single local cm usage query on explicit request. No polling or cache."""
    try:
        result = subprocess.run(
            [_executable(), "usage", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        raise CMError("cm 查询超过 90 秒，请检查网络和账号状态。") from None
    except (OSError, subprocess.CalledProcessError):
        raise CMError("cm 查询失败，请在管理员终端检查 cm usage。") from None
    try:
        return _aggregate(json.loads(result.stdout))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        raise CMError("无法解析 cm usage --json，请检查 colab-manager 版本。") from None


def main() -> int:
    args = sys.argv[1:]
    try:
        if args[:1] == ["report"]:
            if len(args) != 1:
                print("用法：python -m farm.cm report", file=sys.stderr)
                return 2
            print(json.dumps(summary(), ensure_ascii=False, indent=2))
            return 0
        # Preserve cm's original arguments, terminal, signals, and exit status.
        exe = _executable()
        os.execv(exe, [exe, *args])
    except CMError as exc:
        print(exc, file=sys.stderr)
        return 1
    except OSError:
        print("无法启动本机 cm，请检查文件权限和安装。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
