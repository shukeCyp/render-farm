"""Read-only Colab inventory and per-session admission checks for the native window."""

import json
import os
import re
import time
from pathlib import Path

from . import gpu_modes
from .diagnostics import OperationError
from .hub import job_node
from .store import LEASE

SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def inventory(names, cm):
    """No CLI status calls here: those sync and prune *all* sessions, even with -s."""
    if not names:
        return {}
    data = json.loads(cm("usage", *names, "--json"))
    result = {}
    for row in data["accounts"]:
        alias = row["alias"]
        if alias not in names:
            continue
        assignments = row.get("assignments") or []
        ok = bool(row["ok"] and len(assignments) >= row.get("assignments_count", 0))
        items = []
        for i, s in enumerate(assignments):
            gpu = s.get("accelerator")
            if gpu not in gpu_modes.TYPES:
                continue
            name = s.get("session_name") or ""
            named = bool(SESSION.fullmatch(name))
            items.append({"name": name if named else f"未命名 {i + 1}", "gpu": gpu, "named": named})
        result[alias] = {
            "alias": alias,
            "ok": ok,
            "reauth": not ok and "invalid_grant" in str(row.get("error", "")).lower(),
            "balance": row.get("balance"),
            "rate": row.get("rate_hourly"),
            "eligible": [gpu for gpu in row.get("eligible_gpus", []) if gpu in gpu_modes.TYPES],
            "sessions": items,
            "checked": time.time(),
        }
    return result


def preflight(alias, rows, cm, *, retry=False, reserved=()):
    """Check the whole allocation against one consistent inventory before any new requests."""
    acct = inventory([alias], cm).get(alias)
    if not acct or not acct["ok"]:
        if acct and acct.get("reauth"):
            raise OperationError("授权失效", "账号授权已失效，请重新登录。")
        raise OperationError("清单暂不可用", "无法核实云端清单，请刷新算力后重试。")
    # Only retain the local names and busy flags. Never forward CLI session records.
    root = Path(os.getenv("COLAB_MANAGER_HOME", Path.home() / ".config" / "colab-manager")).expanduser()
    try:
        entries = json.loads((root / "accounts" / alias / "sessions.json").read_text())
        busy = {k: bool(v.get("running")) for k, v in entries.items()}
    except FileNotFoundError:
        busy = {}
    except (OSError, ValueError, AttributeError) as exc:
        raise ValueError("会话文件正在更新或不可读，请稍后刷新。") from exc
    live = {s["name"]: s["gpu"] for s in acct["sessions"] if s["named"]}
    counts = {gpu: sum(s["gpu"] == gpu for s in acct["sessions"]) for gpu in gpu_modes.TYPES}
    for session, kind in set(reserved):
        if session not in live:
            counts[kind] += 1
    denied = {}
    for row in rows:
        name, gpu = row["session"], row["gpu"]
        if row["create"]:
            if gpu_modes.flexible(row):
                # A late success wins over a planned switch. Never request a second
                # card for a session already allocated under a different type.
                if retry and name in live:
                    if live[name] not in gpu_modes.choices(row):
                        denied[name] = "同名云端实例的型号未勾选，已停止自动接入，请手动核对。"
                        continue
                    row["gpu"] = gpu = live[name]
                elif retry and any(not s["named"] for s in acct["sessions"]):
                    denied[name] = "有未核实的云端实例，请确认后再切换卡型。"
                    continue
                else:
                    choice = gpu_modes.select(row, counts, acct["eligible"])
                    if not choice:
                        denied[name] = "所选 GPU 无可用名额，请核对勾选的型号、已有实例和账号资格。"
                        continue
                    row["gpu"] = gpu = choice
            if retry and live.get(name) == gpu and not busy.get(name):
                # A previous allocation may have returned after the CLI timed out.
                continue
            if retry and any(s["gpu"] == gpu and not s["named"] for s in acct["sessions"]):
                denied[name] = "同型号实例缺少会话名，请先核实，避免重复计费。"
            elif name in live or name in busy:
                denied[name] = "已存在同名会话，请刷新后接入或改名。"
            elif sum(counts.values()) >= gpu_modes.MAX_SLOTS:
                denied[name] = "该账号已有 5 台 GPU，已达到管理端目标上限。"
            elif row.get("mode") != "all_gpu" and counts[gpu] >= 2:
                denied[name] = f"已有或计划申请 2 张 {gpu}，请复用已有会话。"
            else:
                counts[gpu] += 1
        elif live.get(name) != gpu:
            denied[name] = "未查到该型号的具名会话。"
        elif busy.get(name):
            denied[name] = "该会话正在执行其他工作。"
    return acct, denied


def instances(q, accounts, bindings, progress, monitor):
    """Cloud observation and local worker liveness are separate signals."""
    now = time.time()
    rows = {}
    for acct in accounts:
        for item in acct["sessions"]:
            key = (acct["alias"], item["name"])
            stamp = acct.get("checked", 0)
            rows[key] = {
                "alias": key[0],
                "session": key[1],
                "gpu": item["gpu"],
                "named": item.get("named", True),
                "cloud": "online" if acct["ok"] and now - stamp < 420 else "unknown",
                "stamp": stamp,
                "stage": "未接入",
                "bound": False,
            }
    for item in progress:
        key = item["alias"], item["session"]
        if key[0] not in {a["alias"] for a in accounts}:
            continue
        r = rows.setdefault(
            key,
            {
                "alias": key[0],
                "session": key[1],
                "gpu": item["gpu"],
                "named": True,
                "cloud": "unknown",
                "stamp": 0,
                "bound": False,
            },
        )
        if item.get("active") or item["stamp"] >= r["stamp"]:
            r.update(stage=item["stage"], stamp=max(item["stamp"], r["stamp"]))
            if item["allocated"] and now - item["stamp"] < 420:
                r["cloud"] = "online"
    if not bindings:
        return list(rows.values())
    with q.db() as db:
        nodes = {r["name"] for r in db.execute("SELECT name FROM nodes WHERE last_seen>?", (now - LEASE,))}
        working = {r["worker"] for r in db.execute("SELECT worker FROM jobs WHERE status='running'")}
    checks = {(r["alias"], r["session"]): r["state"] for r in monitor.get("sessions", [])}
    for b in bindings:
        key = b["alias"], b["session"]
        node = job_node(*key)
        r = rows.setdefault(key, dict(**b, named=True, cloud="unknown", stamp=0))
        account = next((a for a in accounts if a["alias"] == b["alias"]), {})
        if account.get("checked", 0) > r["stamp"]:
            observed = (
                "offline"
                if account.get("ok")
                and not any(not s.get("named", True) and s["gpu"] == b["gpu"] for s in account["sessions"])
                else "unknown"
            )
            r.update(cloud=observed, stamp=account["checked"])
        if key in checks and monitor["stamp"] >= r["stamp"]:
            r.update(cloud=checks[key] if now - monitor["stamp"] < 420 else "unknown", stamp=monitor["stamp"])
        paused = (q.path / (node + ".offline")).exists()
        r.update(
            bound=True,
            stage="渲染中"
            if node in working
            else "暂停派单"
            if paused or r["cloud"] == "offline"
            else "空闲"
            if node in nodes
            else "等待心跳",
        )
    return list(rows.values())
