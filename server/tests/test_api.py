"""API tests: the whole stack (simulated KRC -> bridge -> HTTP/WebSocket) in one process."""

import time

import pytest
from fastapi.testclient import TestClient

from krc_twin.api import create_app, with_simulator
from krc_twin.fakekrc import FakeKrc

from .conftest import PASSWORD, USER, free_port


def _wait(client, path, pred, timeout=10.0, **kw):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(path, **kw)
        if pred(r):
            return r
        time.sleep(0.1)
    raise AssertionError(f"{path} never satisfied condition; last: {r.status_code} {r.text[:300]}")


@pytest.fixture
def app(settings):
    sim = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    settings.controller.endpoint = sim.endpoint
    return with_simulator(create_app(settings), sim)


def test_health_state_profile_history(app):
    with TestClient(app) as c:
        r = _wait(c, "/api/health", lambda r: r.status_code == 200)
        assert r.json()["status"] == "ok" and r.json()["read_only"] is True
        s = c.get("/api/state").json()
        assert len(s["joints"]) == 6 and s["stale"] is False
        p = c.get("/api/profile").json()
        assert p["id"] == "kr6_r900_sixx" and p["verified"] is False
        assert len(p["home_points"]) == 7
        time.sleep(0.5)
        h = c.get("/api/history", params={"seconds": 10}).json()
        assert h["stats"]["complete"] >= 5


def test_health_is_503_when_controller_down(app):
    with TestClient(app) as c:
        _wait(c, "/api/health", lambda r: r.status_code == 200)
        c.portal.call(app.state.sim.stop)
        r = _wait(c, "/api/health", lambda r: r.status_code == 503, timeout=8)
        assert r.json()["stale"] is True


def test_websocket_streams_snapshots(app):
    with TestClient(app) as c:
        _wait(c, "/api/health", lambda r: r.status_code == 200)
        with c.websocket_connect("/ws/state") as ws:
            seqs = [ws.receive_json()["seq"] for _ in range(5)]
        assert seqs == sorted(seqs) and len(set(seqs)) == 5


def test_record_replay_export(app):
    with TestClient(app) as c:
        _wait(c, "/api/health", lambda r: r.status_code == 200)
        r = c.post("/api/recordings", json={"name": "demo cycle"})
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
        assert c.post("/api/recordings", json={"name": "x"}).status_code == 409
        time.sleep(1.5)
        stopped = c.post("/api/recordings/stop").json()
        assert stopped["frames"] >= 15 and stopped["incomplete_frames"] == 0
        assert stopped["calibration"][0] == {"name": "A1", "sign": 1.0, "offset_deg": 0.0}
        rec = c.get(f"/api/recordings/{rid}").json()
        assert rec["stats"]["complete"] == stopped["frames"]
        csv = c.get(f"/api/recordings/{rid}/twin.csv")
        assert csv.headers["x-frames-dropped"] == "0"
        assert csv.text.startswith("t,A1_rad,")
        assert c.get("/api/recordings/..%2F..%2Fetc").status_code in (400, 404)
        assert c.get("/api/recordings/20200101T000000Z").status_code == 404
        assert c.post("/api/recordings/stop").status_code == 409


def test_api_token_enforced(settings, monkeypatch):
    monkeypatch.setenv("KRC_TWIN_API_TOKEN", "s3cret")
    sim = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    settings.controller.endpoint = sim.endpoint
    app = with_simulator(create_app(settings), sim)
    with TestClient(app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/api/state", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert c.get("/api/state", headers={"Authorization": "Bearer s3cret"}).status_code == 200
        assert c.get("/api/health").status_code in (200, 503)   # health stays open for probes
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/state") as ws:
                ws.receive_json()
        with c.websocket_connect("/ws/state?token=s3cret") as ws:
            assert "joints" in ws.receive_json()
