"""The native control surface is separate from network clients."""

import json
import threading
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from farm import fleet, hub, lifetime, manager, pairing
from farm.api import create_app


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("COLAB_MANAGER_HOME", str(tmp_path))
    monkeypatch.setattr(manager, "detect", lambda: "192.168.1.2")
    (tmp_path / "accounts.json").write_text(
        json.dumps({"accounts": {"one": {"email": "not shown"}, "two": {}}})
    )
    return manager.Desktop(tmp_path)


def test_operation_is_explicit_and_excludes_sensitive_values(desktop):
    assert [r["alias"] for r in desktop.state()["accounts"]] == ["one", "two"]
    with patch.object(
        manager,
        "_cm",
        return_value=json.dumps(
            {
                "accounts": [
                    {
                        "alias": "one",
                        "email": "not shown",
                        "balance": 7,
                        "ok": True,
                        "assignments": [
                            {"session_name": "desk", "accelerator": "T4", "endpoint": "not shown"}
                        ],
                    }
                ]
            }
        ),
    ):
        assert desktop.refresh()["ok"]
    assert "not shown" not in json.dumps(desktop.state())
    entry = {"alias": "two", "gpu": "L4", "create": True, "session": "desk"}
    desktop._validate([entry])
    with (
        patch.object(
            manager,
            "_cm",
            return_value="",
        ) as cm,
        patch.object(
            manager, "_run", return_value="Blender 5.2.4 · Cycles CUDA · L4 · 64×64 PNG 单采样试渲通过。"
        ) as prep,
    ):
        desktop._allocate(entry, None)
        desktop._record("two", "desk", "L4")
        assert desktop._attach(entry, True)["alias"] == "two"
        assert cm.call_count == 1
        assert cm.call_args_list[0].args == ("@two", "new", "-s", "desk", "--gpu", "L4")
        assert "--blender-only" in prep.call_args.args[0]
    with pytest.raises(ValueError):
        desktop._validate([entry])
    with pytest.raises(ValueError):
        desktop._validate([entry | {"alias": "unknown"}])
    with patch.object(manager, "_cm") as cm:
        assert not desktop.release("two", "not-known")["ok"]
        cm.assert_not_called()
    active = {"alias": "two", "ok": True, "assignments": [{"session_name": "desk", "accelerator": "L4"}]}
    with patch.object(
        manager,
        "_cm",
        side_effect=[
            json.dumps({"accounts": [active]}),
            "ok",
            json.dumps({"accounts": [active | {"assignments": []}]}),
        ],
    ) as cm:
        assert desktop.release("two", "desk")["ok"]
        assert cm.call_args_list[1].args == ("@two", "stop", "-s", "desk")


def test_simple_lan_copy_and_control(desktop):
    d = desktop
    d._url = "http://192.168.1.2:8765"
    assert not d.copy_agent()["ok"]
    with patch.object(d, "_running", return_value=True), patch.object(manager, "_copy") as copy:
        assert d.copy_agent()["ok"]
        line = copy.call_args.args[0]
        assert len(line.splitlines()) == 1 and line.count("http://") == 2
        assert d._url + "/v1/jobs" in line and d._url + "/agent.md" in line
        assert "密钥" not in line and "#" not in line
        assert d.state()["agent"] == line
        assert "devices" not in d.state()
        with patch.object(manager.webbrowser, "open") as web:
            assert d.open_console()["ok"]
            web.assert_called_with(d._url + "/")
            assert d.open_docs()["ok"]
            web.assert_called_with(d._url + "/docs")
        copy.assert_called_once()


def test_no_new_session_over_existing_name_even_before_refresh(desktop):
    row = {"alias": "two", "gpu": "L4", "create": True, "session": "desk.2"}
    report = {
        "accounts": [
            {"ok": True, "alias": "two", "assignments": [{"session_name": "desk.2", "accelerator": "T4"}]}
        ]
    }
    with patch.object(manager, "_cm", return_value=json.dumps(report)) as cm:
        _, denied = fleet.preflight("two", [row], cm)
        assert "同名" in denied["desk.2"]
        cm.assert_called_once_with("usage", "two", "--json")


def test_watch_only_reads_inventory_and_pauses_lost_session(desktop):
    folder = desktop._q.path
    selected = [{"alias": "one", "session": "desk", "gpu": "T4"}]
    missing = {"accounts": [{"alias": "one", "ok": True, "assignments": []}]}
    with patch.object(manager, "_cm", return_value=json.dumps(missing)) as cm:
        lifetime.check_sessions(folder, selected)
        assert cm.call_args.args == ("usage", "one", "--json")
    marker = folder / (hub.job_node("one", "desk") + ".offline")
    assert marker.exists()
    missing["accounts"][0]["assignments"].append({"session_name": "desk", "accelerator": "T4"})
    with patch.object(manager, "_cm", return_value=json.dumps(missing)):
        lifetime.check_sessions(folder, selected)
    assert not marker.exists()


def test_devices_one_queue_scoped_credentials(tmp_path):
    app = create_app(tmp_path, "mine", network=("192.168.1.9", 8765))
    q = app.state.queue
    local = {"Authorization": "Bearer " + q.key("local", "member")}
    with TestClient(app, base_url="https://192.168.1.9:8765", client=("192.168.1.11", 60005)) as c:
        assert c.get("/render_agent.py").status_code == 200
        assert c.get("/internal/claim").status_code == 403
        assert c.get("/v1/jobs", headers=local).status_code == 403
        assert c.get("/v1/pool", headers={**local, "Host": "evil.invalid"}).status_code == 403

        def pair(name):
            code = pairing.issue(q, name)
            r = c.post("/v1/pair", headers={"Authorization": "Bearer " + code})
            assert r.status_code == 200
            assert c.post("/v1/pair", headers={"Authorization": "Bearer " + code}).status_code == 401
            return {"Authorization": "Bearer " + r.json()["token"]}

        a, b = pair("pc1"), pair("pc2")
        assert c.get("/v1/pool", headers=a).json()["blender_only"]
        assert c.post("/v1/check", headers=a, content=hub.PROBE).json()["ok"]
        assert c.get("/v1/jobs", headers=b).json() == []
        sample = c.get("/v1/sample.blend", headers=b).content
        assert len(sample) > 4096
        opts = {
            "name": "scene.blend",
            "engine": "cycles",
            "frame": 7,
            "samples": 4,
            "width": 320,
            "height": 180,
            "denoise": False,
            "transparent": True,
            "camera": "主相机",
            "seed": 0,
            "scale": 75,
        }
        headers = {**a, "Content-Type": "application/octet-stream"}
        job = c.post("/v1/jobs", params=opts, headers=headers, content=sample).json()
        assert job["options"] == {k: v for k, v in opts.items() if k != "name"}
        pairing.revoke(q, "pc1")
        assert c.get("/v1/jobs", headers=a).status_code == 401
        assert c.get("/v1/jobs", headers=b).json()[0]["id"] == job["id"]
        assert c.delete("/v1/jobs/" + job["id"], headers=b).status_code == 200
        for invalid in [
            {"engine": "unknown"},
            {"width": 35},
            {"samples": 0},
            {"engine": "eevee", "seed": 1},
            {"engine": "workbench", "samples": 3},
            {"script": "no"},
            {"kind": "ffmpeg", "name": "x.mp4"},
        ]:
            assert (
                c.post(
                    "/v1/jobs",
                    params={"name": "s.blend", **invalid},
                    headers={**b, "Content-Type": "application/octet-stream"},
                    content=b"x",
                ).status_code
                == 422
            )
        for engine in ("eevee", "workbench"):
            r = c.post(
                "/v1/jobs",
                params={"name": "s.blend", "engine": engine},
                headers={**b, "Content-Type": "application/octet-stream"},
                content=sample,
            )
            assert r.status_code == 202 and r.json()["options"]["engine"] == engine


def test_desktop_docs_only_advertise_valid_inputs(tmp_path):
    schema = create_app(tmp_path, "mine", network=("192.168.1.9", 8765)).openapi()
    fields = {p["name"]: p["schema"] for p in schema["paths"]["/v1/jobs"]["post"]["parameters"]}
    assert fields["kind"]["const"] == "blender"
    assert fields["gpu"]["enum"] == ["auto", "L4", "T4", "G4", "A100", "H100"]
    assert fields["height"]["anyOf"][0]["minimum"] == 16
    assert fields["engine"]["enum"] == ["cycles", "eevee", "workbench"]
    assert "requestBody" in schema["paths"]["/v1/check"]["post"]
    assert all(not p.startswith("/internal") for p in schema["paths"])


def test_can_attach_when_empty_server_is_running(desktop):
    session = {"alias": "one", "gpu": "L4", "create": True, "session": "blender"}
    desktop._host = "192.168.1.2"
    with (
        patch.object(desktop, "_running", return_value=True),
        patch.object(lifetime, "runtime", return_value={"multi": True, "bindings": []}),
        patch.object(fleet, "preflight", return_value=(manager._empty("one"), {})),
        patch.object(desktop, "_allocate"),
        patch.object(desktop, "_attach", side_effect=ValueError("test")) as prepare,
        patch.object(desktop, "_halt") as halt,
    ):
        assert not desktop.launch([session], True, desktop._host, desktop._port)["ok"]
        prepare.assert_called_once_with(session, True)
        halt.assert_not_called()


def test_append_new_account_to_running_supervisor(desktop):
    import fcntl

    d = desktop
    folder = d._q.path
    first = {"alias": "one", "session": "render", "gpu": "L4"}
    second = {"alias": "two", "session": "render", "gpu": "T4"}
    registered = []
    with (folder / "service.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with lifetime.session(folder, d._host, d._port, [first], registered.extend) as update:
            original = lifetime.runtime(folder)
            lifetime.write_private(folder / "attach.json", {"nonce": "stale", "rows": [second]})
            assert not update()
            assert registered == []
            with (
                patch.object(d, "_allocate"),
                patch.object(d, "_attach", return_value=second) as prepare,
                patch.object(fleet, "preflight", return_value=(manager._empty("two"), {})),
                patch.object(d, "_halt") as halt,
                patch.object(manager.subprocess, "Popen") as launch,
                patch.object(lifetime.time, "sleep", side_effect=lambda _: update()),
            ):
                assert not d.launch([first | {"create": False}], True, d._host, d._port)["ok"]
                prepare.assert_not_called()
                row = second | {"create": True}
                assert d.launch([row], True, d._host, d._port)["ok"]
                prepare.assert_called_once_with(row, True)
                halt.assert_not_called()
                launch.assert_not_called()
                assert registered == [second]
                assert d.state()["bindings"] == [first, second]
                assert lifetime.runtime(folder)["nonce"] == original["nonce"]


def test_other_window_cannot_allocate_while_attaching(desktop):
    d = desktop
    row = {"alias": "one", "session": "render", "gpu": "L4", "create": True}
    with lifetime.control(d._q.path), patch.object(d, "_attach") as prepare:
        result = d.launch([row], True, d._host, d._port)
        assert not result["ok"]
        assert "其他管理窗口" in result["message"]
        prepare.assert_not_called()


def test_old_active_supervisor_requires_upgrade_before_allocating(desktop):
    d = desktop
    active = {"alias": "one", "session": "render", "gpu": "L4"}
    legacy = {"nonce": "legacy", "host": d._host, "port": d._port, "bindings": [active]}
    with (
        patch.object(lifetime, "runtime", return_value=legacy),
        patch.object(d, "_attach") as prepare,
        patch.object(d, "_halt") as stop,
    ):
        result = d.launch([active | {"alias": "two", "create": True}], True, d._host, d._port)
        assert not result["ok"]
        assert "旧版" in result["message"]
        prepare.assert_not_called()
        stop.assert_not_called()


def test_batch_and_partial_failure(desktop):
    plan = [
        {"alias": "one", "session": g + str(i), "gpu": g, "create": True}
        for g in ("L4", "T4")
        for i in (1, 2)
    ]
    desktop._validate(plan)
    with pytest.raises(ValueError):
        desktop._validate(plan + [dict(plan[0], session="third")])
    with pytest.raises(ValueError):
        desktop._validate(plan + [plan[1]])
    order = []
    added = []
    live = {"multi": True, "bindings": []}

    def cm(*args, **kwargs):
        if args[0] == "usage":
            return json.dumps({"accounts": [{"alias": "one", "ok": True, "assignments": []}]})
        assert args[0:3] == ("@one", "new", "-s")
        order.append(args[3])
        if args[3] == "T42":
            raise ValueError("无法分配")
        return ""

    def bind(folder, current, rows):
        added.extend(rows)
        live["bindings"] = added.copy()
        return added.copy()

    with (
        patch.object(manager, "_cm", side_effect=cm) as calls,
        patch.object(manager, "_run", return_value="Blender 5.2.4 OK"),
        patch.object(
            lifetime, "runtime", side_effect=lambda _: dict(live, host=desktop._host, port=desktop._port)
        ),
        patch.object(lifetime, "append_bindings", side_effect=bind),
    ):
        result = desktop.launch(plan, True, desktop._host, desktop._port)
        assert result["ok"], result
        assert len(added) == 3 and calls.call_count == 8
        assert order == ["L41", "L42", "T41", "T42"]
        state = desktop.state()
        assert len(state["bindings"]) == 3
        failed = [x for x in state["instances"] if x["session"] == "T42"]
        assert failed[0]["stage"] == "申请未确认"
        assert not desktop.account_action("one", "delete", "one")["ok"]


def test_one_gpu_offline_other_recovers(desktop):
    rows = [{"alias": "one", "session": g, "gpu": g} for g in ("T4", "L4")]
    folder = desktop._q.path
    report = {
        "accounts": [
            {"ok": True, "alias": "one", "assignments": [{"session_name": "T4", "accelerator": "T4"}]}
        ]
    }
    with patch.object(manager, "_cm", return_value=json.dumps(report)):
        lifetime.check_sessions(folder, rows)
    status = fleet.instances(desktop._q, [], rows, [], json.loads((folder / "monitor.json").read_text()))
    assert [r["cloud"] for r in status] == ["online", "offline"]
    assert status[1]["stage"] == "暂停派单"
    assert not (folder / (hub.job_node("one", "T4") + ".offline")).exists()
    report["accounts"][0]["assignments"].append({"session_name": "L4", "accelerator": "L4"})
    with patch.object(manager, "_cm", return_value=json.dumps(report)):
        lifetime.check_sessions(folder, rows)
    assert not (folder / (hub.job_node("one", "L4") + ".offline")).exists()


def test_remove_and_restore(desktop):
    assert desktop.account_action("one", "hide")["ok"]
    assert desktop.state()["hidden"] == ["one"]
    assert desktop.account_action("one", "restore")["ok"]
    assert not desktop.state()["hidden"]
    for count in [1, 0]:
        cm = Mock(
            return_value=json.dumps(
                {"accounts": [{"ok": True, "alias": "one", "assignments_count": count, "assignments": []}]}
            )
        )
        with patch.object(manager, "_cm", cm):
            assert not desktop.account_action("one", "delete", "unmatched")["ok"]
            cm.assert_not_called()
            assert desktop.account_action("one", "delete", "one")["ok"] == (count == 0)
            if count:
                cm.assert_called_once_with("usage", "one", "--json")
            else:
                assert cm.call_args.args == ("auth", "rm", "one", "--yes")


def test_ready_session_does_not_wait_for_slow_account(desktop):
    ready = threading.Event()
    live = {"host": desktop._host, "port": desktop._port, "multi": True, "bindings": []}
    plan = [{"alias": a, "gpu": "L4", "session": "desk", "create": True} for a in ("one", "two")]

    def check(alias, items, cm):
        if alias == "two":
            assert ready.wait(timeout=4)
            raise ValueError("清单未返回")
        return manager._empty(alias), {}

    def bind(folder, current, rows):
        ready.set()
        return rows

    with (
        patch.object(fleet, "preflight", side_effect=check),
        patch.object(desktop, "_allocate"),
        patch.object(desktop, "_attach", return_value=plan[0]),
        patch.object(lifetime, "runtime", return_value=live),
        patch.object(lifetime, "append_bindings", side_effect=bind),
    ):
        result = desktop.launch(plan, True, desktop._host, desktop._port)
    assert result["ok"] and "1 台未接入" in result["message"]


def test_failed_oauth_is_redacted_and_login_is_explicit(desktop):
    data = {"accounts": [{"alias": "two", "ok": False, "error": "invalid_grant secret information"}]}
    with (
        patch.object(manager, "_cm", return_value=json.dumps(data)),
        patch.object(manager, "_run") as run,
        patch.object(manager, "_executable", return_value="/local/cm"),
        patch.object(manager.sys, "platform", "darwin"),
    ):
        assert desktop.refresh()["ok"]
        state = desktop.state()
        assert state["accounts"][1]["reauth"]
        assert "secret information" not in json.dumps(state)
        assert not desktop.login("one")["ok"]
        assert not desktop.login("two;bad")["ok"]
        run.assert_not_called()
        assert desktop.login("two")["ok"]
        assert run.call_args.args[0][-1] == "/local/cm auth login two --open"


def test_release_many_checks_active_before_stopping(desktop):
    entries = [{"session_name": n, "accelerator": "T4"} for n in ("a", "b")]
    live = {"alias": "one", "ok": True, "assignments": entries}

    def report():
        return json.dumps({"accounts": [live]})

    plan = [{"alias": "one", "session": n, "gpu": "T4"} for n in ("a", "b")]
    with patch.object(manager, "_cm", return_value=report()):
        assert desktop.refresh()["ok"]
    known = desktop._q.path.parent / "accounts" / "one" / "sessions.json"
    known.parent.mkdir(parents=True)
    known.write_text(json.dumps({"b": {"running": "exec"}}))
    with patch.object(manager, "_cm", return_value=report()) as cm:
        assert not desktop.release_many(plan)["ok"]
        assert cm.call_count == 1 and cm.call_args.args[0] == "usage"
    known.unlink()
    with patch.object(
        manager,
        "_cm",
        side_effect=[
            report(),
            "ok",
            ValueError("failed"),
            json.dumps({"accounts": [live | {"assignments": entries[1:]}]}),
        ],
    ) as cm:
        result = desktop.release_many(plan)
        assert not result["ok"] and "已确认释放 1 台" in result["message"]
        assert [r["session"] for r in desktop.state()["instances"]] == ["b"]
        assert [call.args[-1] for call in cm.call_args_list if call.args[0] == "@one"] == ["a", "b"]


def test_failed_new_reconciles_without_second_allocation(desktop):
    row = {"alias": "one", "gpu": "T4", "session": "r1", "create": True}
    account = {"alias": "one", "ok": True, "assignments": [{"session_name": "r1", "accelerator": "T4"}]}
    with (
        patch.object(
            manager, "_cm", side_effect=[manager.diagnose("timed out"), json.dumps({"accounts": [account]})]
        ) as cm,
        patch.object(manager, "_run", return_value="") as prepare,
    ):
        desktop._allocate(row, None)
        assert desktop._attach(row, True)["session"] == "r1"
        assert [call.args[0] for call in cm.call_args_list] == ["@one", "usage"]
        prepare.assert_called_once()


@pytest.mark.parametrize(
    ("text", "stage"),
    [
        ("Allocation refused (precondition failed)", "分配被拒"),
        ("Backend rejected accelerator", "卡型被拒"),
        ("SSL: CERTIFICATE_VERIFY_FAILED", "证书错误"),
        ("WebSocketConnectionClosedException", "内核连接断开"),
    ],
)
def test_error_classification_redacts_tokens(text, stage):
    with patch.object(
        manager.subprocess,
        "run",
        return_value=manager.subprocess.CompletedProcess([], 1, "", text + " token=secret"),
    ):
        with pytest.raises(manager.OperationError) as exc:
            manager._run(["cm"])
        assert exc.value.stage == stage and "secret" not in str(exc.value)


def test_window_callbacks_do_not_hold_open_a_closed_window():
    closing = threading.Event()
    delivered = threading.Event()
    calls = []

    class Window:
        def evaluate_js(self, script):
            calls.append((script, threading.current_thread().daemon))
            delivered.set()
            return 42

    window = Window()
    manager._guard_webview_callbacks(window, closing)
    assert window.evaluate_js("6 * 7") == 42
    callback = 'window.pywebview._returnValuesCallbacks["launch"]["id"]({value:1})'
    assert window.evaluate_js(callback) is None
    assert delivered.wait(2)
    assert calls[-1] == (callback, True)
    closing.set()
    window.evaluate_js(callback)
    window.evaluate_js("2 + 3")
    assert len(calls) == 2


def test_add_account_validates_before_opening_login(desktop):
    with patch.object(desktop, "_authorize", return_value="授权中") as authorize:
        for bad in ("", "ONE", "auto", "other;login", "../path", "-s", "x" * 33):
            assert not desktop.add_account(bad)["ok"]
        authorize.assert_not_called()
        assert desktop.add_account("new-3")["ok"]
        authorize.assert_called_once_with("add", "new-3")
        assert desktop.has_account("two")
        assert not desktop.has_account("new-3")


@pytest.mark.parametrize("card", ["A100", "G4", "H100"])
def test_personal_wide_gpu_pool_and_submit(tmp_path, card):
    app = create_app(tmp_path, "mine", network=("192.168.1.9", 8765), lan=True)
    with TestClient(app, base_url="http://192.168.1.9:8765", client=("192.168.1.11", 60005)) as c:
        q = app.state.queue
        assert not q.claim("node", card, ["blender"])
        assert c.get("/v1/pool").json()["nodes"][0]["gpu"] == card
        sample = c.get("/v1/sample.blend").content
        for gpu in (card, "auto"):
            reply = c.post(
                "/v1/jobs",
                params={"name": "sample.blend", "gpu": gpu},
                headers={"Content-Type": "application/octet-stream"},
                content=sample,
            )
            assert reply.status_code == 202, reply.text
            job = q.claim("node-" + gpu, card, ["blender"])
            assert job["id"] == reply.json()["id"]
            assert c.get("/v1/jobs/" + job["id"]).json()["assigned_gpu"] == card
