"""Each FIFO slot tries a single eligible GPU at a time, using one stable session name."""

from . import lifetime
from .render import GPU_TYPES

MODES = {"fixed": "指定卡型", "prefer_l4": "L4 优先", "any": "L4 / T4 轮换", "all_gpu": "自选 GPU"}
TYPES = GPU_TYPES
LEGACY = ("L4", "T4")
MAX_SLOTS = lifetime.MAX_SLOTS  # Desktop target only. Colab does not promise a fixed concurrency quota.


def flexible(row):
    return row.get("create") and row.get("mode", "fixed") in ("prefer_l4", "any", "all_gpu")


def choices(row):
    """Keep one immutable rotation order for this request, independent of subsequent UI changes."""
    if row.get("mode") != "all_gpu":
        if "gpu_choices" in row:
            raise ValueError("仅自选 GPU 模式支持勾选卡型。")
        return LEGACY
    if "gpu_choices" not in row:
        return TYPES  # Plans from the earlier all-GPU window.
    selected = row["gpu_choices"]
    if (
        not isinstance(selected, list)
        or not selected
        or any(g not in TYPES for g in selected)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError("请至少选择一种支持的 GPU，不能重复选择。")
    return tuple(g for g in TYPES if g in selected)


def validate(rows):
    for row in rows:
        if row.get("mode", "fixed") not in MODES or row["gpu"] not in TYPES:
            raise ValueError("抢卡模式或卡型无效。")
        allowed = choices(row)
        if row.get("mode") == "all_gpu" and row["gpu"] not in allowed:
            raise ValueError("申请型号不在勾选范围内。")
    lifetime.validate_bindings(rows)
    for row in rows:
        if not row.get("create") or flexible(row):
            continue
        count = sum(
            other["alias"] == row["alias"] and other["gpu"] == row["gpu"] and not flexible(other)
            for other in rows
        )
        if count > 2:
            raise ValueError("指定卡型每种最多 2 台，更多请用自选 GPU。")


def after_failure(row, failures):
    if row["mode"] == "prefer_l4":
        return "T4" if failures >= 3 else "L4"
    order = choices(row)
    return order[(order.index(row["gpu"]) + 1) % len(order)]


def select(row, counts, eligible):
    expanded = row["mode"] == "all_gpu"
    types = choices(row)
    if sum(counts.values()) >= MAX_SLOTS:
        return None
    start = types.index(row["gpu"]) if row["gpu"] in types else 0
    order = types[start:] + types[:start]
    # Never invent an entitlement when requesting premium GPUs.
    return next(
        (
            g
            for g in order
            if (expanded or counts[g] < 2) and (g in eligible or (not expanded and not eligible))
        ),
        None,
    )
