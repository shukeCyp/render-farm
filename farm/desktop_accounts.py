"""Local desktop controls. The caller holds the desktop control lock for mutations."""

import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .mine import spool

_FILE = "hidden-accounts.json"
_UNKNOWN = "无法核实该账号的云端实例，未删除。请检查 cm 登录状态后重试。"


def _validate(folder, alias):
    if not isinstance(alias, str):
        raise ValueError("请选择有效的 cm 账号别名。")  # noqa: TRY004
    spool(folder, alias)  # Same full-match and reserved-name rules as render jobs.


def hidden(folder: Path) -> list[str]:
    try:
        aliases = json.loads((folder / _FILE).read_text(encoding="utf-8"))
        if not isinstance(aliases, list):
            raise TypeError
        for alias in aliases:
            _validate(folder, alias)
        return sorted(set(aliases))
    except FileNotFoundError:
        return []
    except (OSError, TypeError, ValueError) as exc:
        raise ValueError(f"无法读取已移出的账号列表，请检查 {_FILE}。") from exc


def _write(folder, names):
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(dir=folder) as tmp:
            staged = Path(tmp) / _FILE
            staged.write_text(json.dumps(sorted(names)), encoding="utf-8")
            staged.chmod(0o600)
            staged.replace(folder / _FILE)
    except OSError as exc:
        raise ValueError("未能更新已移出的账号列表，请检查本机目录权限。") from exc


def hide(folder: Path, alias: str) -> None:
    _validate(folder, alias)
    _write(folder, set(hidden(folder)) | {alias})


def restore(folder: Path, alias: str) -> None:
    _validate(folder, alias)
    names = hidden(folder)
    if alias in names:
        names.remove(alias)
        _write(folder, names)


def _check_idle(cm, alias):
    try:
        report = json.loads(cm("usage", alias, "--json"))
        (row,) = report["accounts"]
        if row["alias"] != alias or row["ok"] is not True:
            raise ValueError
        count, assignments = row["assignments_count"], row["assignments"]
        if type(count) is not int or count < 0 or not isinstance(assignments, list):
            raise ValueError
        total = report.get("summary", {}).get("total_active_assignments", count)
        if type(total) is not int or total < 0:
            raise ValueError
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
    ):
        raise ValueError(_UNKNOWN) from None
    if count or assignments or total:
        raise ValueError("该账号仍有云端实例，请先保存结果并释放所有实例后再删除。")


def remove(folder: Path, alias: str, confirmation: str, cm) -> None:
    """Delete a confirmed, idle cm login only. Never stop or revoke a cloud account."""
    _validate(folder, alias)
    if confirmation != alias:
        raise ValueError("请输入完全一致的账号别名确认删除。")
    names = hidden(folder)
    _check_idle(cm, alias)
    try:
        cm("auth", "rm", alias, "--yes")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise ValueError("cm 未确认删除成功，请刷新账号列表核对。") from None
    if alias in names:
        names.remove(alias)
        try:
            _write(folder, names)
        except ValueError as exc:
            raise ValueError("已删除本机 cm 登录信息，但未能更新已移出列表。") from exc
