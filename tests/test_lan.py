"""Direct desktop LAN access never leaks into the isolated CLI or team endpoints."""

import hashlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from farm import api, hub

NETWORK = "192.168.19.10", 8765
ORIGIN = "http://192.168.19.10:8765"
LOCAL = "http://127.0.0.1:8765"
SEND = {"Content-Type": "application/octet-stream"}


@pytest.fixture
def app(tmp_path):
    with patch.object(hub.sys, "platform", "test"):
        return api.create_app(tmp_path, mode="mine", network=NETWORK, lan=True)


def test_lan_no_credentials_and_no_cloud_management(app, tmp_path, monkeypatch):
    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        assert client.get("/healthz").json() == {"ok": True, "mode": "mine", "lan": True}
        assert client.get("/docs").status_code == 200
        schema = client.get("/openapi.json").json()
        assert "securitySchemes" not in schema["components"]
        assert all("security" not in r for path in schema["paths"].values() for r in path.values())
        assert not any(path.startswith("/internal") for path in schema["paths"])
        assert client.post("/internal/claim").status_code == 403
        assert client.post("/v1/pair").status_code == 404
        assert client.get("/render_agent.py").status_code == 404
        assert client.post("/launch").status_code == 404
        assert client.get("/v1/pool").json()["blender_only"]
        proof = client.post("/v1/check", headers=SEND, content=hub.PROBE)
        assert proof.json() == {
            "ok": True,
            "bytes": len(hub.PROBE),
            "sha256": hashlib.sha256(hub.PROBE).hexdigest(),
        }
        assert client.get("/v1/jobs").json() == []
        sample = client.get("/v1/sample.blend")
        sample.raise_for_status()
        assert len(sample.content) > 4096
        # Single-frame submission is disabled in LAN mode (must use default whole-shot or frame..frame_end)
        assert (
            client.post(
                "/v1/jobs",
                params={"name": "sample.blend", "engine": "cycles", "frame": 3},
                content=sample.content,
                headers={**SEND, "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"},
            ).status_code
            == 422
        )
        # Callers cannot pick specific GPUs or nodes; coordinator exclusively controls scheduling.
        for bad_sched in (
            {"name": "sample.blend", "gpu": "LOCAL", "frame": 1, "frame_end": 3},
            {"name": "sample.blend", "gpu": "CPU", "frame": 1, "frame_end": 3},
            {"name": "sample.blend", "node": "win-1"},
            {"name": "sample.blend", "worker": "win-1"},
            {"name": "sample.blend", "priority": "high"},
        ):
            assert (
                client.post(
                    "/v1/jobs",
                    params=bad_sched,
                    content=sample.content,
                    headers={**SEND, "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"},
                ).status_code
                == 422
            )
        response = client.post(
            "/v1/jobs",
            params={"name": "sample.blend", "engine": "cycles", "frame": 1, "frame_end": 3},
            content=sample.content,
            headers={**SEND, "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"},
        )
        assert response.status_code == 202, response.text
        ident = response.json()["id"]
        assert response.json()["gpu"] == "auto"
        assert response.json()["options"]["frame"] == 1
        assert response.json()["options"]["frame_end"] == 3
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "Agent内网.md").write_text("GET {{BASE}}/v1/pool POST {{BASE}}/v1/jobs")
        monkeypatch.setattr(api, "ROOT", tmp_path)
        guide = client.get("/agent.md")
        assert guide.status_code == 200
        assert guide.text == f"GET {ORIGIN}/v1/pool POST {ORIGIN}/v1/jobs"
        message = hub.lan_message(*NETWORK)
        assert ORIGIN + "/agent.md" in message and ORIGIN + "/v1/jobs" in message and "\n" not in message

    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 44000)) as client:
        assert client.get("/v1/jobs").json()[0]["id"] == ident
        assert client.get("/v1/jobs/" + ident).json()["gpu"] == "auto"
        assert client.delete("/v1/jobs/" + ident, headers={"Origin": LOCAL}).json()["status"] == "cancelled"


def test_lan_rejects_bad_hosts_proxies_and_browser_cross_site_writes(app):
    with TestClient(app, base_url=ORIGIN, client=("192.168.19.51", 41000)) as client:
        for bad in (
            {"Host": "evil.example"},
            {"Host": "127.0.0.1:8765"},
            {"Host": "192.168.19.10:8766"},
            {"Forwarded": "for=192.168.19.11"},
            {"X-Forwarded-For": "192.168.19.11"},
            {"X-Forwarded-Host": "192.168.19.10"},
            {"X-Real-IP": "192.168.19.11"},
            {"Origin": "null"},
            {"Origin": "https://example.org"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            assert (
                client.post("/v1/jobs?name=scene.blend", headers=SEND | bad, content=b"scene").status_code
                == 403
            )
        assert client.get("/v1/jobs").json() == []


@pytest.mark.parametrize(
    ("base", "peer"),
    [
        (ORIGIN, "192.168.20.10"),
        (ORIGIN, "10.0.1.11"),
        (ORIGIN, "8.8.8.8"),
        (ORIGIN, "no.ip"),
        (LOCAL, "192.168.19.51"),
        ("https://192.168.19.10:8765", "192.168.19.51"),
    ],
)
def test_lan_only_serves_its_subnet(app, base, peer):
    with TestClient(app, base_url=base, client=(peer, 51112)) as client:
        assert client.get("/v1/jobs").status_code == 403


def test_lan_requires_private_mine_endpoint(tmp_path):
    for mode, network in [("team", NETWORK), ("mine", None), ("mine", ("0.0.0.0", 8765))]:
        with pytest.raises(ValueError):
            api.create_app(tmp_path, mode=mode, network=network, lan=True)


def test_lan_macos_mask_and_fallback():
    with patch.object(hub.sys, "platform", "darwin"), patch.object(hub.subprocess, "check_output") as config:
        config.return_value = "inet 10.0.1.6 netmask 0xffffff00\ninet 192.168.19.10 netmask 0xfffffe00"
        assert str(hub.lan_subnet(NETWORK[0])) == "192.168.18.0/23"
        config.return_value = "inet 192.168.19.10 netmask 0x00000000"
        assert str(hub.lan_subnet(NETWORK[0])) == "192.168.19.0/24"
        config.side_effect = OSError("missing ifconfig")
        assert str(hub.lan_subnet(NETWORK[0])) == "192.168.19.0/24"
