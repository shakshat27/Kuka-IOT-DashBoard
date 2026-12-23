"""One test per way this bridge once misled its reader, or would have broken in a real deployment."""

import asyncio
import math
import sqlite3
import time
from types import SimpleNamespace

import pytest
from asyncua import Client, ua
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import krc_twin.sim_model as sim_model
from krc_twin.api import create_app, with_simulator
from krc_twin.bridge import KrcBridge
from krc_twin.config import HealthConfig, Settings, load_settings
from krc_twin.fakekrc import FakeKrc
from krc_twin.health import HealthEngine
from krc_twin.profile import forward_kinematics, load_profile
from krc_twin.recorder import Frame, Recorder, motion_stats
from krc_twin.sim_model import SimModel, Wear, pose_at
from krc_twin.trends import TrendStore

from .conftest import PASSWORD, USER, free_port, wait_for
from .test_condition import VIB, J, sample


async def _connected(b):
    await wait_for(lambda: b.conn.state == "connected" and all(b.values[f"joint.{j}.position"].good for j in J))


# ---------------- read-only ----------------

def _plain_client(sim):
    c = Client(sim.endpoint)
    c.set_user(USER)
    c.set_password(PASSWORD)
    return c


async def test_guard_refuses_writes_even_when_the_controller_would_accept_them(settings, sim):
    """The node is writable for this user, so only the bridge itself stands between a bug and a write."""
    settings.controller.endpoint = sim.endpoint
    node = sim.n["SpeedOverride"]
    await node.set_writable()
    async with _plain_client(sim) as plain:      # the server really does accept it from anyone else
        await plain.get_node(node.nodeid).write_value(70.0, ua.VariantType.Double)
        assert await node.read_value() == 70.0
        await plain.get_node(node.nodeid).write_value(100.0, ua.VariantType.Double)
    b = KrcBridge(settings)
    await b.start()
    try:
        await _connected(b)
        mine = b.link._client.get_node(node.nodeid)
        with pytest.raises(PermissionError, match="WriteRequest"):
            await mine.write_value(50.0, ua.VariantType.Double)
        with pytest.raises(PermissionError, match="CallRequest"):
            await b.link._client.nodes.server.call_method("0:GetMonitoredItems", ua.Variant(1, ua.VariantType.UInt32))
        with pytest.raises(PermissionError, match="AddNodesRequest"):
            await b.link._client.nodes.objects.add_object(2, "x")
        assert await node.read_value() == 100.0
        assert b.conn.state == "connected"
    finally:
        await b.stop()


def test_every_client_in_the_package_is_the_guarded_one():
    from pathlib import Path

    import krc_twin
    for p in Path(krc_twin.__file__).parent.glob("*.py"):
        text = p.read_text(encoding="utf-8")
        assert p.name == "readonly.py" or " Client(" not in text, f"{p.name} opens an unguarded client"


# ---------------- old data must not look live ----------------

async def test_values_of_an_earlier_session_are_not_good_in_the_next(settings, sim, monkeypatch):
    """Condition signals whose rediscovery fails after a reconnect kept their old value as Good, forever."""
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await _connected(b)
        await wait_for(lambda: "controller.emergency_stop" in b.values and b.values["controller.emergency_stop"].good)

        async def broken(*a):
            raise RuntimeError("browse refused")

        monkeypatch.setattr(b, "_discover", broken)
        await sim.restart()
        await wait_for(lambda: b.conn.sessions >= 2 and not b.stale, timeout=20)
        await asyncio.sleep(0.5)
        assert not b.values["controller.emergency_stop"].good
        assert "controller.temperature" not in b.numeric_sample()
    finally:
        await b.stop()


async def test_joints_are_live_before_slow_discovery_finishes(settings, sim, monkeypatch):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)

    async def slow(*a):
        await asyncio.sleep(60)

    monkeypatch.setattr(b, "_discover", slow)
    await b.start()
    try:
        t0 = time.monotonic()
        await _connected(b)
        assert time.monotonic() - t0 < 5 and not b.stale
    finally:
        await b.stop()


async def test_silent_subscription_and_wall_clock_steps(settings, sim, monkeypatch):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await _connected(b)
        await wait_for(lambda: b.conn.clock_offset_s is not None)
        assert abs(b.conn.clock_offset_s) < 1 and b.conn.server_state == "Running"
        # the PC clock being corrected by an hour, either way, says nothing about the controller
        real = time.time
        for step in (3600, -3600):
            with monkeypatch.context() as m:
                m.setattr(time, "time", lambda: real() + step)
                assert not b.stale
        # heartbeat reads answered, but the subscription no longer publishes: looks like a robot at rest
        b.link._sub, b.link._sub_since = SimpleNamespace(
            last_publish_at=None, parameters=b.link._sub.parameters), time.monotonic() - 30
        b.conn.last_alive = time.monotonic()
        assert b.stale
        # and the session is rebuilt because of it
        await wait_for(lambda: b.conn.sessions >= 2 and not b.stale)
    finally:
        await b.stop()


async def test_controller_reporting_fault_state_is_stale(settings, sim):
    b = KrcBridge(settings)
    b.conn.state, b.conn.last_alive = "connected", time.monotonic()
    assert not b.stale
    b.conn.server_state = "CommunicationFault"
    assert b.stale


@pytest.mark.parametrize("unit_id,text,raw,want", [
    (4405297, "rad", 1.0, math.degrees(1.0)), (17476, "°", 30.0, 30.0), (-1, "rev", 0.5, None)])
async def test_position_unit_is_converted_or_refused_never_guessed(settings, sim, unit_id, text, raw, want):
    settings.controller.endpoint = sim.endpoint
    eu = sim._server.get_node("ns=8;s=5001.Robot.Axes.A1.ParameterSet.ActualPosition.EngineeringUnits")
    await eu.write_value(ua.EUInformation(UnitId=unit_id, DisplayName=ua.LocalizedText(text)))
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.values["joint.A2.position"].good)
        b._on_value(b.node_map.signals["joint.A1.position"].node_id, ua.DataValue(ua.Variant(raw, ua.VariantType.Double)))
        v = b.values["joint.A1.position"]
        if want is None:
            assert not v.good and v.status == "UnexpectedUnit:rev" and b.snapshot()["joints"][0]["twin_rad"] is None
        else:
            assert v.good and v.value == pytest.approx(want)
    finally:
        await b.stop()


# ---------------- health engine ----------------

def monitor(hours, *, wear=(), idle=lambda t: False, ambient=None, tau=600, segment=None, restart_at=None, seed=1):
    """Default detector settings against a motor whose real time constant is ``tau``."""
    model = SimModel(seed=seed, wear=list(wear))
    model.motor_tau_s = tau
    cfg = HealthConfig()
    eng, events = HealthEngine(cfg, J, VIB, sample_hz=0.5), []
    old = sim_model.SEGMENT_S
    try:
        for i in range(int(hours * 1800)):
            t = 2.0 * i
            if ambient:
                model.ambient_c = ambient(t)
            if segment:
                sim_model.SEGMENT_S = segment(t)
            if restart_at and t == restart_at * 3600:
                state, eng = eng.baseline_state(), HealthEngine(cfg, J, VIB, sample_hz=0.5)
                eng.load_baseline(state)
            s = model.step(2.0, frozen=idle(t))
            events += eng.ingest(s.t, sample(s))
    finally:
        sim_model.SEGMENT_S = old
    assert not eng.learning
    return eng, [e for e in events if e.level != "info"]


def breaks(t):   # 15 minutes standing still every two hours
    return t % 7200 < 900


@pytest.mark.parametrize("case", [
    dict(hours=11, segment=lambda t: 2.5 if t < 7 * 3600 else 1.5),          # a faster program
    dict(hours=12, idle=breaks, tau=300), dict(hours=12, idle=breaks, tau=1800),   # time constant guessed wrong
    dict(hours=11, ambient=lambda t: 25 + 6 * min(1, max(0, t / 3600 - 5) / 3)),   # the hall warms up
    dict(hours=11, idle=lambda t: breaks(t) or t > 36000, restart_at=10.05),   # bridge restart, motors still hot
], ids=["program", "tau_short", "tau_long", "ambient", "restart"])
def test_healthy_robot_in_changing_conditions_raises_no_alert(case):
    _, alerts = monitor(**case)
    assert alerts == [], [a.message for a in alerts]


def test_wear_is_still_found_with_breaks_and_a_warming_hall():
    eng, alerts = monitor(11, idle=breaks, ambient=lambda t: 25 + 6 * min(1, max(0, t / 3600 - 5) / 3),
                          wear=[Wear("gearbox", axis=3, start_s=7 * 3600, ramp_s=3 * 3600, severity=0.6)])
    assert {a.scope for a in alerts} == {"A3"}, [a.message for a in alerts]
    assert {a.feature for a in alerts if a.level == "alarm"} >= {"A3.v_rms", "A3.motor_temperature", "A3.kurtosis"}


def test_unlearned_conditions_are_reported_not_judged():
    eng, _ = monitor(8, segment=lambda t: 2.5 if t < 6 * 3600 else 1.5)
    f = eng.state()["scopes"]["A5"]["features"]
    assert f["motor_temperature"]["state"] == "not_comparable" and f["motor_temperature"]["score"] is None
    assert eng.state()["scopes"]["A5"]["level"] == "unknown"      # not "ok": nothing on A5 was judged
    a3 = eng.state()["scopes"]["A3"]                              # nor when only its kurtosis could be
    assert (a3["level"], a3["judged"], a3["judgeable"]) == ("partial", 1, 4)


def test_parked_robot_does_not_complete_a_baseline():
    eng = HealthEngine(HealthConfig(window_s=10, baseline_windows=5, thermal_tau_s=10), J, sample_hz=1)
    for t in range(2000):
        eng.ingest(float(t), {k: v for j in J for k, v in
                              ((f"joint.{j}.speed", 0.0), (f"joint.{j}.motor_temperature", 25.0))})
    assert eng.learning and eng.state()["baseline_wait"] == "robot is not moving"


def _hot(eng, t0, n, temp):
    ev = []
    for t in range(t0, t0 + n):
        s = {f"joint.{j}.position": 0.0 for j in J}
        if temp is not None:
            s["joint.A1.motor_temperature"] = temp
        ev += eng.ingest(float(t), s)
    return ev


def test_hard_limit_does_not_clear_because_the_sensor_went_silent():
    eng = HealthEngine(HealthConfig(window_s=10, baseline_windows=5), J, sample_hz=1)
    assert [e.level for e in _hot(eng, 0, 30, 130.0)] == ["alarm"]
    assert _hot(eng, 30, 40, None) == []
    assert eng.state()["scopes"]["A1"]["level"] == "alarm"
    assert [e.level for e in _hot(eng, 70, 40, 40.0)] == ["ok"]


def test_state_is_never_ok_without_evidence_and_alarms_survive_a_restart():
    eng, _ = monitor(8, wear=[Wear("gearbox", axis=3, start_s=5 * 3600, ramp_s=1800, severity=0.6)])
    again = HealthEngine(HealthConfig(), J, VIB, sample_hz=0.5)
    assert {s["level"] for s in again.state()["scopes"].values()} == {"learning"}
    again.load_baseline(eng.baseline_state())
    levels = {k: s["level"] for k, s in again.state()["scopes"].items()}
    assert levels["A3"] == "alarm" and levels["A1"] == "unknown"
    # link lost: after the next window nothing is judged any more
    t = eng.window.start
    for k in range(200):
        eng.ingest(t + k, {})
    assert eng.state()["scopes"]["A1"]["level"] == "unknown" and eng.state()["scopes"]["A3"]["level"] == "alarm"


def test_monitoring_continues_after_the_pc_clock_is_set_back():
    eng = HealthEngine(HealthConfig(window_s=10, baseline_windows=5), J, sample_hz=1)
    _hot(eng, 100_000, 25, 40.0)
    seen = eng.windows_seen
    _hot(eng, 50_000, 40, 40.0)
    assert eng.windows_seen > seen


# ---------------- trend store ----------------

def test_trend_points_do_not_average_across_an_outage(tmp_path):
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=10)
    base = (time.time() // 1000) * 1000 - 50_000
    for i in list(range(100)) + list(range(2000, 2100)):
        st.add(base + 10 * i, {"x": 1.0 if i < 1000 else 9.0})
    st.flush()
    pts = st.series("x", base, base + 21_000, max_points=50)
    assert len(pts) <= 51 and {p["mean"] for p in pts} == {1.0, 9.0}
    gap = max(b["t"] - a["t"] for a, b in zip(pts, pts[1:]))
    assert gap > 1.5 * st.point_s(base, base + 21_000, 50)      # what the chart uses to break the line
    st.close()


def test_large_trend_store_queries_do_not_scan_everything(tmp_path):
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=60)
    now = int(time.time() // 60)
    st._db.executemany("INSERT INTO agg VALUES (?,?,1,0,0,0)",
                       ((f"s{k:02d}", now - i) for k in range(20) for i in range(20_000)))
    st._db.commit()
    steps = 0

    def count():
        nonlocal steps
        steps += 1

    for db in (st._db, getattr(st, "_rdb", st._db)):
        db.set_progress_handler(count, 1000)
    assert len(st.signals()) == 20
    st.prune()
    assert steps < 100          # a full scan of 400 000 rows takes thousands
    st.close()


def test_bucket_size_change_does_not_redate_history(tmp_path):
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=60)
    t = time.time() - 3600
    st.add(t, {"x": 1.0})
    st.close()
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=5)
    assert abs(st.series("x", time.time() - 7200)[0]["t"] - t) <= 60
    st.close()


def test_failed_write_leaves_a_gap_is_reported_and_recovers(tmp_path, monkeypatch):
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=10)
    t = (time.time() // 10) * 10 - 100
    st.add(t, {"x": 1.0})
    st._db.execute("PRAGMA query_only=1")              # the disk refuses writes
    with pytest.raises(sqlite3.OperationalError):
        st.add(t + 10, {"x": 2.0})
    st.add(t + 11, {"x": 2.0})                         # not retried on every sample
    st.error = "x"
    st._db.execute("PRAGMA query_only=0")
    st.add(t + 20, {"x": 3.0})
    assert st.error is None and [p["t"] for p in st.series("x", t - 50)] == [t + 10, t + 20]
    st.close()


# ---------------- recorder ----------------

def test_peak_speed_is_not_inflated_by_publishing_steps():
    """20 Hz frames of values that arrive every 100 ms are stairs: frame-to-frame speed read double."""
    frames = [Frame(t=i * 0.05, stale=False, q_deg=[50.0 * 0.1 * (i // 2)], temp_c=[None]) for i in range(200)]
    assert motion_stats(frames, ["A1"])["A1"]["peak_speed_dps"] == pytest.approx(50.0, rel=0.26)


def test_recording_left_open_by_a_crash_is_recovered(tmp_path):
    r = Recorder(tmp_path, ["A1"])
    rid = r.start("crash", {})["id"]
    for i in range(5):
        r.tick(Frame(t=1000.0 + i, stale=False, q_deg=[1.0], temp_c=[None]))
    r.active.fh.flush()
    after = Recorder(tmp_path, ["A1"])
    after.recover()
    m = after.meta(rid)
    r.active.fh.close()
    assert m["frames"] == 5 and m["stopped_at"] == 1004.0 and m["stop_reason"].startswith("interrupted")


# ---------------- API ----------------

@pytest.fixture
def app(settings):
    sim = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    settings.controller.endpoint = sim.endpoint
    return with_simulator(create_app(settings), sim)


def _wait_live(c):
    deadline = time.monotonic() + 10
    while c.get("/api/health").status_code != 200:
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_other_websites_cannot_use_the_api_through_the_browser(app):
    evil, good = {"Origin": "https://evil.example"}, {"Origin": "http://localhost:3000"}
    with TestClient(app) as c:
        _wait_live(c)
        for path in ("/api/condition/baseline/reset", "/api/recordings/stop"):   # bodyless: no CORS preflight
            assert c.post(path, headers=evil).status_code == 403
        assert c.post("/api/recordings/stop", headers=good).status_code == 409
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/state", headers=evil) as ws:
                ws.receive_json()
        with c.websocket_connect("/ws/state", headers=good) as ws:
            assert "joints" in ws.receive_json()


def test_disk_failure_stops_neither_the_stream_nor_the_monitoring(app, monkeypatch):
    def full(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")

    with TestClient(app) as c:
        _wait_live(c)
        c.post("/api/recordings", json={"name": "x"})
        monkeypatch.setattr(app.state.store, "add", full)
        monkeypatch.setattr(app.state.recorder, "tick", lambda f: full())
        time.sleep(0.3)
        with c.websocket_connect("/ws/state") as ws:
            assert ws.receive_json()["recording"] is None
        seen = app.state.engine.window.n
        time.sleep(0.5)
        assert app.state.engine.window.n > seen
        assert "disk is full" in c.get("/api/condition").json()["storage_error"]


def test_condition_says_when_it_is_stale(app):
    with TestClient(app) as c:
        _wait_live(c)
        assert c.get("/api/condition").json()["stale"] is False
        c.portal.call(app.state.sim.stop)
        deadline = time.monotonic() + 8
        while not c.get("/api/condition").json()["stale"]:
            assert time.monotonic() < deadline
            time.sleep(0.1)


def test_baseline_is_not_carried_over_to_another_controller(settings):
    settings.controller.endpoint = "opc.tcp://127.0.0.1:1"
    app = create_app(settings)
    app.state.store.put(f"baseline:kr16_2:{settings.health.window_s}", {"baseline_done": 999, "models": {}})
    app.state.store.close()
    settings.controller.endpoint = "opc.tcp://127.0.0.1:2"
    app = create_app(settings)
    assert app.state.engine.learning
    assert any("controller changed" in e["message"] for e in app.state.store.events())
    app.state.store.close()


def test_misspelt_setting_is_an_error():
    raw = load_settings().model_dump()
    raw["health"]["motor_temp_alarm"] = 90
    with pytest.raises(ValueError, match="motor_temp_alarm"):
        Settings.model_validate(raw)


# ---------------- kinematics, against a second method ----------------

def _wrist_and_flange(profile_id, q):
    """Planar trigonometry with KUKA conventions: A1 turns clockwise from above, A2/A3 tip forward/down."""
    d = {"kr16_2": dict(z=0.675, r=0.26, up=0.68, fore=0.67, off=-0.035, fl=0.158),
         "kr6_r900_sixx": dict(z=0.4, r=0.025, up=0.455, fore=0.42, off=0.035, fl=0.08)}[profile_id]
    a1, a2, a3, a5 = (math.radians(q[i]) for i in (0, 1, 2, 4))
    p = a2 + a3
    r = d["r"] + d["up"] * math.cos(a2) + d["fore"] * math.cos(p) + d["off"] * math.sin(p)
    z = d["z"] - d["up"] * math.sin(a2) - d["fore"] * math.sin(p) + d["off"] * math.cos(p)
    rf, zf = r + d["fl"] * math.cos(p + a5), z - d["fl"] * math.sin(p + a5)   # holds for A4 = 0
    return tuple((x * math.cos(a1), -x * math.sin(a1), h) for x, h in ((r, z), (rf, zf)))


@pytest.mark.parametrize("profile_id", ["kr16_2", "kr6_r900_sixx"])
@pytest.mark.parametrize("q", [(0, -90, 90, 0, 0, 0), (35, -45, 105, 0, -60, 20), (-120, -10, -40, 0, 75, 300)])
def test_forward_kinematics_matches_independent_trigonometry(profile_id, q):
    pts = forward_kinematics(load_profile(profile_id), list(q))
    wrist, flange = _wrist_and_flange(profile_id, q)
    assert pts[4] == pytest.approx(wrist, abs=1e-9)
    assert pts[6] == pytest.approx(flange, abs=1e-9)


def test_kr16_2_reach_is_the_published_1611_mm():
    a3 = -math.degrees(math.atan2(0.035, 0.67))     # wrist offset in line with the upper arm
    w = forward_kinematics(load_profile("kr16_2"), [0, 0, a3, 0, 0, 0])[4]
    assert max(w[0], 0) == pytest.approx(1.611, abs=5e-4)


def test_simulated_poses_stay_within_the_profile():
    p = load_profile("kr16_2")
    for i in range(400):
        assert all(j.within_limits(q) for j, q in zip(p.joints, pose_at(i * 0.05)))
