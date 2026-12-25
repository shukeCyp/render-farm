"""No network, real coordinator with a simulated cloud."""

import json
import threading
from unittest.mock import patch

import pytest

from farm import lifetime, manager, retries
from farm.diagnostics import diagnose

ROW = {"alias": "lab", "session": "desk", "gpu": "T4", "create": True}
DENIED = "Allocation refused (precondition failed)"


def test_unlimited_timers_and_retry_after():
    queue = retries.AllocationRetries()
    with patch("farm.retries.time.monotonic") as clock:
        for n in range(100):
            clock.return_value = n * 10
            assert queue.schedule(ROW, diagnose(DENIED))
            assert queue.snapshot()[0]["number"] == n + 1
            clock.return_value += 9
            assert queue.take() == ({}, [], 1)
            clock.return_value += 1
            assert queue.take()[0] == {"lab": [ROW]}
        assert queue.schedule(ROW, diagnose("HTTP 429 Retry-After: 120"))
        assert queue.snapshot()[0]["remaining"] == 120
        queue.stop()
        assert queue.take() == ({}, [ROW], None)
        assert not queue.schedule(ROW, diagnose(DENIED))


@pytest.mark.parametrize(
    "message",
    [
        "invalid_grant",
        "quota exceeded",
        "backend rejected accelerator",
        "HTTP 403",
        "certificate verify failed",
    ],
)
def test_permanent_failure(message):
    queue = retries.AllocationRetries()
    assert not queue.schedule(ROW, diagnose(message))
    assert not queue.schedule(ROW | {"create": False}, diagnose(DENIED))


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("COLAB_MANAGER_HOME", str(tmp_path))
    monkeypatch.setattr(manager, "detect", lambda: "192.168.1.2")
    (tmp_path / "accounts.json").write_text(json.dumps({"accounts": {"lab": {}}}))
    live = {"host": "192.168.1.2", "port": 8765, "nonce": "test", "multi": True, "bindings": []}
    monkeypatch.setattr(lifetime, "runtime", lambda _: live.copy())

    def bind(folder, current, rows):
        live["bindings"] = current["bindings"] + rows
        return live["bindings"]

    monkeypatch.setattr(lifetime, "append_bindings", bind)
    return manager.Desktop(tmp_path)


def report(found=False):
    sessions = [{"session_name": "desk", "accelerator": "T4"}] if found else []
    return json.dumps({"accounts": [{"alias": "lab", "ok": True, "assignments": sessions}]})


@pytest.mark.parametrize("late", [True, False])
def test_recover_without_double_allocation(desktop, late):
    calls = [report(), diagnose(DENIED), report(), report(late)]
    if not late:
        calls.extend([diagnose(DENIED), report(), report(), "ok"])
    with (
        patch.object(manager, "_cm", side_effect=calls) as cm,
        patch.object(manager, "_run", return_value="") as prepare,
        patch.object(retries, "INTERVAL", 0),
    ):
        result = desktop.launch([ROW], True, desktop._host, desktop._port)
        assert result["ok"], result
        assert sum(call.args[0] == "@lab" for call in cm.call_args_list) == (1 if late else 3)
        prepare.assert_called_once()
    assert not desktop.state()["retries"]
    assert len(desktop.state()["bindings"]) == 1


def test_stop_during_pending_request(desktop):
    waiting = threading.Event()
    resume = threading.Event()

    def deny(*args, **kwargs):
        if args[0] == "usage":
            return report()
        waiting.set()
        assert resume.wait(3)
        raise diagnose(DENIED)

    with patch.object(manager, "_cm", side_effect=deny) as cm:
        t = threading.Thread(target=desktop.launch, args=([ROW], True, desktop._host, desktop._port))
        t.start()
        assert waiting.wait(3)
        desktop.stop_retries()
        resume.set()
        t.join(3)
        assert not t.is_alive()
        assert cm.call_count == 3
        assert desktop.state()["instances"][0]["stage"] == "已停止重试"


def test_blender_error_does_not_retry_allocation(desktop):
    with (
        patch.object(manager, "_cm", side_effect=[report(), "ok"]) as cm,
        patch.object(manager, "_run", side_effect=diagnose("timed out")),
    ):
        assert not desktop.launch([ROW], True, desktop._host, desktop._port)["ok"]
        assert cm.call_count == 2
        assert not desktop.state()["retries"]


def test_head_keeps_account_during_retry(desktop):
    order = []

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report()
        order.append(args[3])
        if len(order) < 3:
            raise diagnose(DENIED)
        return ""

    rows = [ROW, ROW | {"session": "next", "gpu": "L4"}]
    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value=""),
        patch.object(retries, "INTERVAL", 0),
    ):
        result = desktop.launch(rows, True, desktop._host, desktop._port)
        assert result["ok"] and order == ["desk", "desk", "desk", "next"]


@pytest.mark.parametrize(("error", "stop_all"), [(DENIED, False), (DENIED, True), ("invalid_grant", False)])
def test_skip_only_advances_one_head(desktop, error, stop_all):
    order = []
    waiting = threading.Event()

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report()
        order.append(args[3])
        if args[3] == "desk":
            raise diagnose(error)
        return ""

    def mark(row, stage, allocated=False):
        original(row, stage, allocated)
        if "等待重试" in stage or "等待跳过" in stage:
            waiting.set()

    original = desktop._mark
    rows = [ROW, ROW | {"session": "next", "gpu": "L4"}]
    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value=""),
        patch.object(desktop, "_mark", side_effect=mark),
    ):
        thread = threading.Thread(
            target=desktop.launch, args=(rows, True, desktop._host, desktop._port), daemon=True
        )
        thread.start()
        assert waiting.wait(timeout=3)
        try:
            assert [q["position"] for q in desktop.state()["queues"]] == [1, 2]
            assert order == ["desk"]
            if stop_all:
                desktop.stop_retries()
            else:
                desktop.stop_retries("lab", "desk")
            thread.join(3)
            assert not thread.is_alive()
            assert order == (["desk"] if stop_all else ["desk", "next"])
        finally:
            desktop.stop_retries()


def test_distinct_accounts_overlap_while_same_account_prepares(desktop):
    desktop._accounts["other"] = manager._empty("other")
    first = threading.Barrier(2, timeout=3)
    second = threading.Event()

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report().replace("lab", args[1])
        if args[3] == "desk":
            first.wait()
        else:
            second.set()
        return ""

    def prepare(argv, timeout=0):
        if "desk" in argv:
            assert second.wait(timeout=3)
        return ""

    rows = [ROW, ROW | {"session": "next"}, ROW | {"alias": "other"}]
    with patch.object(manager, "_cm", side_effect=cloud), patch.object(manager, "_run", side_effect=prepare):
        assert desktop.launch(rows, True, desktop._host, desktop._port)["ok"]
        assert len(desktop.state()["bindings"]) == 3


@pytest.mark.parametrize(
    ("code", "expected"), [(502, "有效的上游响应"), (503, "暂时无法处理"), (504, "超时")]
)
def test_retry_shows_exact_upstream_code(code, expected):
    err = diagnose(f"Backend returned HTTP {code} while allocating runtime token=secret")
    q = retries.AllocationRetries()
    assert q.schedule(ROW, err)
    info = q.snapshot()[0]
    assert info["reason"] == f"HTTP {code}" and expected in info["detail"]
    assert "secret" not in str(info)


def test_attach_release_and_refresh_while_retrying(desktop):
    live = lifetime.runtime(desktop._q.path)
    online = {"a", "b", "c", "d"}
    attached = []
    held = threading.Event()
    resume = threading.Event()
    waiting = threading.Event()

    def cloud(*args, **kw):
        if args[0] == "usage":
            return json.dumps(
                {
                    "accounts": [
                        {
                            "alias": "lab",
                            "ok": True,
                            "assignments": [
                                {"session_name": n, "accelerator": "L4" if n in ("a", "b") else "T4"}
                                for n in sorted(online)
                            ],
                        }
                    ]
                }
            )
        if args[1] == "stop":
            online.remove(args[3])
            return ""
        raise diagnose("HTTP 503")

    def prepare(argv, **kw):
        if "a" in argv:
            held.set()
            assert resume.wait(6)
        return ""

    def bind(folder, current, rows):
        assert current["bindings"] == live["bindings"]
        attached.extend(rows)
        live["bindings"] = attached.copy()
        return attached.copy()

    def detach(folder, current, rows):
        assert current["bindings"] == live["bindings"]
        attached[:] = [r for r in attached if r not in rows]
        live["bindings"] = attached.copy()
        return attached.copy()

    original = desktop._mark

    def mark(row, stage, allocated=False):
        original(row, stage, allocated)
        if "等待重试" in stage:
            waiting.set()

    def launch(rows):
        return desktop.launch(rows, True, desktop._host, desktop._port)

    def row(n, gpu):
        return ROW | {"session": n, "gpu": gpu, "create": False}

    a, b = [row(n, "L4") for n in ("a", "b")]
    c, d = [row(n, "T4") for n in ("c", "d")]
    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", side_effect=prepare),
        patch.object(desktop, "_mark", side_effect=mark),
        patch.object(lifetime, "runtime", side_effect=lambda _: live.copy()),
        patch.object(lifetime, "append_bindings", side_effect=bind),
        patch.object(lifetime, "detach_bindings", side_effect=detach),
    ):
        assert desktop.refresh()["ok"]
        # Simulate free capacity during initial check, then discover two more sessions.
        online.remove("c")
        online.remove("d")
        thread = threading.Thread(target=launch, args=([ROW],), daemon=True)
        thread.start()
        join = threading.Thread(target=launch, args=([a, b],), daemon=True)
        try:
            assert waiting.wait(3)
            online.update(("c", "d"))
            assert desktop.refresh()["ok"] and not desktop.state()["busy"]
            assert desktop.state()["retries"][0]["reason"] == "HTTP 503"
            join.start()
            assert held.wait(3)
            assert not desktop.release_many([a])["ok"]
            assert not launch([a])["ok"]
            assert not launch([ROW | {"session": "other"}])["ok"]
            assert desktop.release_many([c, d])["ok"]
            assert online == {"a", "b"}
            resume.set()
            join.join(3)
            assert not join.is_alive()
            assert len(attached) == 2
            assert desktop.release_many([a, b])["ok"]
            assert not attached and not online
            assert thread.is_alive() and desktop.state()["retries"]
        finally:
            resume.set()
            desktop.stop_retries()
            thread.join(3)
        assert not desktop.state()["active"]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("prefer_l4", ["L4", "L4", "L4", "T4", "T4"]),
        ("any", ["L4", "T4", "L4", "T4", "L4"]),
        ("fixed", ["L4"] * 5),
    ],
)
def test_gpu_selection_sequence(desktop, mode, expected):
    seen = []

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report()
        seen.append(args[-1])
        if len(seen) < 5:
            raise diagnose("HTTP 503")
        return ""

    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value="") as prepare,
        patch.object(retries, "INTERVAL", 0),
    ):
        result = desktop.launch([ROW | {"mode": mode, "gpu": "L4"}], True, desktop._host, desktop._port)
        assert result["ok"] and seen == expected
        assert desktop.state()["bindings"][0]["gpu"] == expected[-1]
        assert prepare.call_args[0][0][-2] == expected[-1]


def test_auto_respects_card_limits_even_if_inventory_is_stale(desktop):
    seen = []

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report()
        seen.append(args[-1])
        return ""

    with patch.object(manager, "_cm", side_effect=cloud), patch.object(manager, "_run", return_value=""):
        rows = [ROW | {"mode": "any", "gpu": "L4", "session": f"auto{i}"} for i in range(4)]
        assert desktop.launch(rows, True, desktop._host, desktop._port)["ok"]
        assert seen == ["L4", "L4", "T4", "T4"]
        assert len(desktop.state()["bindings"]) == 4


def test_auto_reconciles_late_card_before_switch(desktop):
    late = json.dumps(
        {
            "accounts": [
                {"alias": "lab", "ok": True, "assignments": [{"accelerator": "L4", "session_name": "desk"}]}
            ]
        }
    )
    with (
        patch.object(manager, "_cm", side_effect=[report(), diagnose("HTTP 503"), report(), late]) as cm,
        patch.object(manager, "_run", return_value=""),
        patch.object(retries, "INTERVAL", 0),
    ):
        assert desktop.launch([ROW | {"mode": "any", "gpu": "L4"}], True, desktop._host, desktop._port)["ok"]
        assert cm.call_count == 4 and desktop.state()["bindings"][0]["gpu"] == "L4"


def test_close_wakes_all_timers_and_cancels_queue(desktop):
    sleeping = threading.Event()
    original = desktop._mark

    def mark(row, stage, allocated=False):
        original(row, stage, allocated)
        if "等待重试" in stage:
            sleeping.set()

    rows = [ROW, ROW | {"session": "next"}]
    with (
        patch.object(manager, "_cm", side_effect=[report(), diagnose(DENIED), report()]) as cm,
        patch.object(desktop, "_mark", side_effect=mark),
        patch.object(desktop, "_halt") as halt,
    ):
        thread = threading.Thread(target=desktop.launch, args=(rows, True, desktop._host, desktop._port))
        thread.start()
        try:
            assert sleeping.wait(2)
            retry = desktop.state()["retries"][0]
            assert retry["reason"] == "HTTP 412"
            assert "本次申请 T4" in retry["detail"]
            assert "L4 × 0、T4 × 0" in retry["detail"]
            with desktop._action:
                assert desktop._can_close()
            desktop._close()
            thread.join(1)
            assert not thread.is_alive()
            assert not desktop.state()["active"]
            assert not desktop.launch(rows, True, desktop._host, desktop._port)["ok"]
            halt.assert_not_called()
            assert cm.call_count == 3
        finally:
            desktop.stop_retries()
            thread.join(2)


def test_close_does_not_block_on_inflight_or_start_preparation(desktop):
    sent, finish = threading.Event(), threading.Event()

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report()
        sent.set()
        assert finish.wait(3)
        return "ok"

    rows = [ROW, ROW | {"session": "next"}]
    with patch.object(manager, "_cm", side_effect=cloud) as cm, patch.object(manager, "_run") as run:
        thread = threading.Thread(target=desktop.launch, args=(rows, True, desktop._host, desktop._port))
        thread.start()
        try:
            assert sent.wait(2)
            assert desktop._can_close()
            assert thread.is_alive()
        finally:
            finish.set()
            thread.join(2)
        assert not thread.is_alive()
        assert cm.call_count == 2
        run.assert_not_called()
        assert desktop.state()["accounts"][0]["sessions"] == [{"name": "desk", "gpu": "T4"}]


def test_offline_binding_releases_local_slot_after_second_check(desktop, monkeypatch):
    active = {"alias": "lab", "gpu": "T4", "session": "live"}
    lost = active | {"session": "old"}
    live = lifetime.runtime(None) | {"can_detach": True, "bindings": [active, lost]}
    monkeypatch.setattr(lifetime, "runtime", lambda _: live.copy())
    desktop._resume()
    marker = desktop._q.path / (manager.job_node("lab", "old") + ".offline")
    marker.touch()
    requested = []

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return report(True).replace("desk", "live")
        assert args[1] == "new"
        requested.append(args[-1])
        if len(requested) == 1:
            raise diagnose(DENIED)
        return "ok"

    def remove(folder, current, rows):
        assert rows == [lost]
        live["bindings"] = [active]
        return live["bindings"]

    def append(folder, current, rows):
        live["bindings"] = current["bindings"] + rows
        return live["bindings"]

    with (
        patch.object(lifetime, "detach_bindings", side_effect=remove) as detach,
        patch.object(lifetime, "append_bindings", side_effect=append),
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value=""),
        patch.object(retries, "INTERVAL", 0),
    ):
        desktop._prune_offline({"lab": {"ok": False}})
        desktop._prune_offline({"lab": {"ok": True, "sessions": [{"name": "?", "named": False}]}})
        desktop._prune_offline({"lab": {"ok": True, "sessions": [{"name": "old", "named": True}]}})
        desktop._prune_offline({"lab": {"ok": True, "sessions": [], "checked": 0}})
        detach.assert_not_called()
        assert desktop.launch([ROW | {"mode": "any", "gpu": "L4"}], True, desktop._host, desktop._port)["ok"]
        detach.assert_called_once()
        assert requested == ["L4", "T4"]
        assert [r["session"] for r in desktop.state()["bindings"]] == ["live", "desk"]


@pytest.mark.parametrize("last", ["G4", "A100", "H100"])
def test_all_gpu_rotates_only_eligible_card_types(desktop, last):
    seen = []
    eligible = ["CPU", "V5E1", "T4", last]

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return json.dumps({"accounts": [{"alias": "lab", "ok": True, "eligible_gpus": eligible}]})
        seen.append(args[-1])
        if len(seen) == 1:
            raise diagnose(DENIED)
        return "ok"

    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value="") as prep,
        patch.object(retries, "INTERVAL", 0),
    ):
        row = ROW | {"mode": "all_gpu", "gpu": "L4"}
        assert desktop.launch([row], True, desktop._host, desktop._port)["ok"]
        assert seen == ["T4", last]
        assert prep.call_args.args[0][-2] == last
        assert desktop.state()["bindings"][0]["gpu"] == last


def test_fill_five_counts_existing_and_rejects_sixth(desktop):
    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return json.dumps({"accounts": [{"alias": "lab", "ok": True, "eligible_gpus": ["T4", "CPU"]}]})
        assert args[-1] == "T4"
        return "ok"

    with (
        patch.object(manager, "_cm", side_effect=cloud) as cm,
        patch.object(manager, "_run", return_value=""),
    ):
        rows = [ROW | {"session": f"auto{i}", "mode": "all_gpu"} for i in range(6)]
        for part in (rows[:1], rows[1:5]):
            assert desktop.launch(part, True, desktop._host, desktop._port)["ok"]
        assert len(desktop.state()["bindings"]) == 5
        assert not desktop.launch(rows[5:], True, desktop._host, desktop._port)["ok"]
        assert sum(c.args[0] == "@lab" for c in cm.call_args_list) == 5


def test_no_gpu_entitlement_never_falls_back_to_cpu(desktop):
    account = {"alias": "lab", "ok": True, "eligible_gpus": ["CPU", "V5E1"]}
    with patch.object(manager, "_cm", return_value=json.dumps({"accounts": [account]})) as cm:
        assert not desktop.launch([ROW | {"mode": "all_gpu"}], True, desktop._host, desktop._port)["ok"]
        assert cm.call_count == 1 and cm.call_args.args[0] == "usage"


@pytest.mark.parametrize(
    ("selected", "eligible", "expected"),
    [
        (["T4", "A100"], ["T4", "G4", "A100", "H100", "L4"], ["T4", "A100", "T4"]),
        (["T4", "H100"], ["H100", "A100"], ["H100"] * 3),
        (["G4"], ["T4", "G4", "H100"], ["G4"] * 3),
    ],
)
def test_selected_cards_only_during_retry(desktop, selected, eligible, expected):
    seen = []

    def cloud(*args, **kwargs):
        if args[0] == "usage":
            return json.dumps({"accounts": [{"alias": "lab", "ok": True, "eligible_gpus": eligible}]})
        seen.append(args[-1])
        if len(seen) < 3:
            assert desktop.save_gpu_choices(["L4"])["ok"]
            assert desktop.state()["queues"][0]["gpu_choices"] == selected
            raise diagnose(DENIED)
        return "ok"

    with (
        patch.object(manager, "_cm", side_effect=cloud),
        patch.object(manager, "_run", return_value=""),
        patch.object(retries, "INTERVAL", 0),
    ):
        row = ROW | {"mode": "all_gpu", "gpu": selected[0], "gpu_choices": selected}
        assert desktop.launch([row], True, desktop._host, desktop._port)["ok"]
        assert seen == expected


@pytest.mark.parametrize("selected", [[], ["CPU"], ["V5E1"], ["L4", "L4"], ["T4", "unknown"], "T4", None])
def test_bad_selection_cannot_trigger_allocation(desktop, selected):
    with patch.object(manager, "_cm") as cm:
        row = ROW | {"mode": "all_gpu", "gpu_choices": selected}
        assert not desktop.launch([row], True, desktop._host, desktop._port)["ok"]
        assert not desktop.save_gpu_choices(selected)["ok"]
        cm.assert_not_called()


def test_unsupported_subset_and_unexpected_late_result(desktop):
    row = ROW | {"mode": "all_gpu", "gpu_choices": ["A100", "T4"]}
    unsupported = {"alias": "lab", "ok": True, "eligible_gpus": ["L4", "H100"]}
    with patch.object(manager, "_cm", return_value=json.dumps({"accounts": [unsupported]})) as cm:
        assert not desktop.launch([row], True, desktop._host, desktop._port)["ok"]
        assert cm.call_count == 1 and cm.call_args.args[0] == "usage"
    other = unsupported | {"assignments": [{"session_name": "desk", "accelerator": "H100"}]}
    with patch.object(manager, "_cm", return_value=json.dumps({"accounts": [other]})) as cm:
        _, denied = manager.fleet.preflight("lab", [row], cm, retry=True)
        assert "未勾选" in denied["desk"]


def test_card_preferences_survive_restart_without_tasks(desktop):
    assert desktop.save_gpu_choices(["H100", "T4"])["ok"]
    assert not desktop.save_gpu_choices([])["ok"]
    state = manager.Desktop(desktop._home).state()
    assert state["gpu_choices"] == ["T4", "H100"]
    assert not state["queues"]
