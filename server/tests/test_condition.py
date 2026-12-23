"""Predictive-maintenance layer: detector quality (offline, hours of simulated time), discovery of
OPC 40010 condition signals, external vibration sensors, trend storage, and the API."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from krc_twin.api import create_app, with_simulator
from krc_twin.bridge import NOT_OFFERED, KrcBridge
from krc_twin.config import DiscoveredSignal, ExternalSignal, ExternalSource, HealthConfig, NamespaceRef
from krc_twin.fakekrc import VIB_NS_URI, FakeKrc, FakeVibrationSensor, SimRig
from krc_twin.health import HealthEngine
from krc_twin.sim_model import VIBRATION_AXES, SimModel, Wear
from krc_twin.trends import TrendStore

from .conftest import PASSWORD, USER, free_port, wait_for

J = [f"A{i}" for i in range(1, 7)]
VIB = {f"A{a}": {"v_rms": f"vibration.A{a}.v_rms", "kurtosis": f"vibration.A{a}.kurtosis"} for a in VIBRATION_AXES}


def sample(s, with_speed=True):
    d = {}
    for i, j in enumerate(J):
        d[f"joint.{j}.position"] = s.q[i]
        if with_speed:
            d[f"joint.{j}.speed"] = s.speed[i]
        d[f"joint.{j}.motor_temperature"] = s.temp[i]
        d[f"joint.{j}.effective_load_rate"] = float(round(s.load_rate[i]))   # UInt16 on the wire
    for a in VIBRATION_AXES:
        if a in s.vib_rms:
            d[f"vibration.A{a}.v_rms"] = s.vib_rms[a]
            d[f"vibration.A{a}.kurtosis"] = s.vib_kurtosis[a]
    d["controller.cabinet_fan_speed"] = s.cabinet_fan_rpm
    d["controller.temperature"] = s.cabinet_temp
    return d


def run(hours, wear=(), seed=1, hz=2.0, with_speed=True):
    model = SimModel(seed=seed, wear=list(wear))
    eng = HealthEngine(HealthConfig(window_s=60, baseline_windows=120, thermal_tau_s=100), J, VIB, sample_hz=hz)
    events = []
    for _ in range(int(hours * 3600 * hz)):
        s = model.step(1 / hz)
        events += eng.ingest(s.t, sample(s, with_speed))
    return eng, [e for e in events if e.level != "info"]


# ---------------- detector quality ----------------

@pytest.mark.parametrize("seed", [1, 2, 3])
def test_healthy_robot_raises_no_alerts_over_ten_hours(seed):
    eng, alerts = run(10, seed=seed)
    assert not eng.learning
    assert alerts == [], [a.message for a in alerts]


def test_healthy_without_actual_speed_uses_position_and_stays_quiet():
    """Controllers that don't offer ActualSpeed: speed is derived from position."""
    eng, alerts = run(6, with_speed=False)
    assert alerts == [], [a.message for a in alerts]


def test_gearbox_wear_on_a3_alarms_on_a3_only_and_in_time():
    start, ramp = 3 * 3600, 3 * 3600
    eng, alerts = run(7, wear=[Wear("gearbox", axis=3, start_s=start, ramp_s=ramp, severity=0.6)])
    assert {a.scope for a in alerts} == {"A3"}, [(a.scope, a.message) for a in alerts]
    first_alarm = min(a.t for a in alerts if a.level == "alarm")
    assert first_alarm - start < 0.5 * ramp          # caught in the first half of the wear ramp
    assert {a.feature for a in alerts} >= {"A3.v_rms", "A3.motor_temperature", "A3.kurtosis"}
    assert eng.state()["scopes"]["A3"]["level"] == "alarm"
    assert eng.state()["scopes"]["A1"]["level"] == "ok"


def test_failing_cabinet_fan_is_a_controller_alert():
    eng, alerts = run(6, wear=[Wear("fan", start_s=3 * 3600, ramp_s=2 * 3600, severity=0.5)], seed=5)
    assert {a.scope for a in alerts} == {"controller"}
    assert any(a.feature == "controller.cabinet_fan_speed" and a.level == "alarm" for a in alerts)


def test_hard_limit_alarms_once_and_clears_once():
    cfg = HealthConfig(window_s=10, baseline_windows=5, motor_temp_alarm_c=80)
    eng = HealthEngine(cfg, J)
    events = []
    for k in range(400):     # 200 s too hot, then 200 s normal, at 1 Hz
        temp = 95.0 if k < 200 else 40.0
        events += eng.ingest(float(k), {f"joint.{j}.motor_temperature": temp for j in J})
    a1 = [e for e in events if e.feature == "A1.motor_temperature"]
    assert [e.level for e in a1] == ["alarm", "ok"]


def test_link_down_during_learning_does_not_complete_baseline():
    """Empty samples (controller unreachable) must neither count as baseline nor fake a 'learned' event."""
    cfg = HealthConfig(window_s=10, baseline_windows=5, thermal_tau_s=10)
    eng = HealthEngine(cfg, J, sample_hz=20)
    events = []
    for k in range(20 * 600):          # 10 minutes at 20 Hz with nothing from the controller
        events += eng.ingest(k / 20, {})
    assert eng.learning and eng.baseline_done == 0
    assert not any(e.message.startswith("baseline learned") for e in events)
    model, t0 = SimModel(seed=1), 600.0  # link comes up: learning proceeds normally
    for k in range(20 * 80):
        s = model.step(0.05)
        events += eng.ingest(t0 + k / 20, sample(s))
    assert not eng.learning


def test_baseline_survives_restart():
    eng, _ = run(2.5)
    st = eng.baseline_state()
    fresh = HealthEngine(HealthConfig(window_s=60, baseline_windows=120, thermal_tau_s=100), J, VIB)
    assert fresh.learning
    fresh.load_baseline(st)
    assert not fresh.learning and fresh.models["A3.v_rms"].learned


# ---------------- trend store ----------------

def test_trend_store_aggregates_and_merges(tmp_path):
    st = TrendStore(tmp_path / "t.sqlite", bucket_s=10)
    base = (time.time() // 10) * 10 - 1000          # bucket-aligned, recent (retention keeps it)
    for i in range(30):
        st.add(base + i, {"x": float(i)})
    st.flush()
    pts = st.series("x", base - 1, base + 100)
    assert [p["n"] for p in pts] == [10, 10, 10]
    assert pts[0]["mean"] == pytest.approx(4.5) and pts[0]["min"] == 0 and pts[2]["max"] == 29
    st.add(base + 1, {"x": 100.0})   # same bucket again after a "restart": merged, not duplicated
    st.flush()
    assert st.series("x", base - 1, base + 100)[0]["n"] == 11
    st.add_event(time.time(), "alarm", "A3", "A3.v_rms", "msg", {"score": 7})
    assert st.events()[0]["data"] == {"score": 7}
    st.close()


# ---------------- discovery against the simulated KRC ----------------

async def test_condition_signals_found_by_browse_name_with_types(settings, sim):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.conn.state == "connected" and b.values.get("joint.A1.effective_load_rate")
                       and b.values["joint.A1.effective_load_rate"].good, timeout=15)
        await wait_for(lambda: b.values.get("controller.total_power_on_time") is not None
                       and b.values["controller.total_power_on_time"].good)
        # found by name at the simulator's arbitrary numeric ids, not by a guessed string id
        assert b.discovery["joint.A1.speed"].startswith("ns=8;i=9")
        assert b.discovery["controller.temperature"].startswith("ns=7;i=9")
        v = b.values
        assert v["joint.A1.brake_released"].value is True and v["joint.A1.brake_released"].good
        assert isinstance(v["controller.total_power_on_time"].value, str)
        assert isinstance(v["controller.start_up_time"].value, float)          # datetime -> epoch
        assert v["controller.emergency_stop"].value is False
        assert v["robot.speed_override"].value == 100.0
        assert b.conn.last_error is None
        snap = b.snapshot()
        assert snap["joints"][0]["condition"]["effective_load_rate"]["unit"] == "%"
        assert snap["controller"]["cabinet_fan_speed"]["good"] is True
    finally:
        await b.stop()


async def test_optional_signal_not_offered_is_not_an_error(settings, sim):
    settings.controller.endpoint = sim.endpoint
    settings.condition.motor["winding_resistance"] = DiscoveredSignal(browse_name="NoSuchVariable")
    settings.condition.controller["ups_runtime"] = DiscoveredSignal(browse_name="NoSuchEither")
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.conn.state == "connected")
        await asyncio.sleep(0.5)
        assert b.values["joint.A2.winding_resistance"].status == NOT_OFFERED
        assert b.discovery["controller.ups_runtime"] == "not offered"
        assert b.conn.last_error is None and not b.stale
    finally:
        await b.stop()


def _vib_source(port):
    return ExternalSource(
        name="vibration", endpoint=f"opc.tcp://127.0.0.1:{port}", simulated=True, stale_after_s=3,
        heartbeat_interval_s=0.3, namespaces={"vib": NamespaceRef(uri=VIB_NS_URI, fallback_index=2)},
        signals={f"A{a}.{f}": ExternalSignal(node=f"{{vib}};s=A{a}Gearbox.{f}", joint=f"A{a}")
                 for a in VIBRATION_AXES for f in ("v_rms", "kurtosis")})


async def test_external_vibration_source_flows_and_fails_independently(settings, sim):
    vib = FakeVibrationSensor(sim.model, port=free_port())
    await vib.start()
    settings.controller.endpoint = sim.endpoint
    settings.external_sources = [_vib_source(vib.port)]
    b = KrcBridge(settings)
    await b.start()
    try:
        link = b.externals[0][1]
        await wait_for(lambda: link.values.get("vibration.A3.v_rms") is not None
                       and link.values["vibration.A3.v_rms"].good, timeout=15)
        assert "vibration.A3.v_rms" in b.numeric_sample()
        await vib.stop()
        await wait_for(lambda: link.stale, timeout=10)
        assert "vibration.A3.v_rms" not in b.numeric_sample()     # stale sensor data is not used
        assert not b.stale                                          # controller unaffected
        snap = b.snapshot()
        assert snap["external"]["vibration"]["stale"] is True and snap["external"]["vibration"]["simulated"]
    finally:
        await b.stop()
        await vib.stop()


# ---------------- API ----------------

def test_condition_api_and_sim_wear(settings):
    krc = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    vib = FakeVibrationSensor(krc.model, port=free_port())
    settings.controller.endpoint = krc.endpoint
    settings.external_sources = [_vib_source(vib.port)]
    settings.health.window_s, settings.health.baseline_windows, settings.health.thermal_tau_s = 1, 5, 1
    app = with_simulator(create_app(settings), SimRig(krc, vib))
    with TestClient(app) as c:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st = c.get("/api/condition").json()
            if not st["learning"]:
                break
            time.sleep(0.3)
        assert not st["learning"], st
        assert st["vibration_configured"] is True
        assert st["discovery"]["joint.A3.effective_load_rate"].startswith("ns=8;i=")
        assert "A3" in st["scopes"] and "controller" in st["scopes"]
        assert "joint.A1.motor_temperature" in c.get("/api/condition/signals").json()["signals"]
        pts = []
        while len(pts) < 2 and time.monotonic() < deadline + 10:  # stored once per window; a busy PC lags behind
            pts = c.get("/api/condition/trend", params={"signal": "joint.A1.motor_temperature", "hours": 1}).json()["points"]
            time.sleep(0.2)
        assert len(pts) >= 2
        events = c.get("/api/condition/events").json()["events"]
        assert any(e["message"].startswith("baseline learned") for e in events)
        r = c.post("/api/sim/wear", json={"kind": "gearbox", "axis": 3, "ramp_s": 60})
        assert r.status_code == 200 and r.json()["wear"][0]["axis"] == 3
        assert c.post("/api/sim/wear", json={"kind": "laser"}).status_code == 422
        assert c.post("/api/condition/baseline/reset").json()["learning"] is True


def test_sim_routes_absent_in_real_mode_and_protected_by_token(settings, monkeypatch):
    settings.controller.endpoint = "opc.tcp://127.0.0.1:1"
    with TestClient(create_app(settings)) as c:
        assert c.post("/api/sim/wear", json={}).status_code in (404, 405)
    monkeypatch.setenv("KRC_TWIN_API_TOKEN", "t0k")
    krc = FakeKrc(port=free_port(), username=USER, password=PASSWORD)
    settings.controller.endpoint = krc.endpoint
    with TestClient(with_simulator(create_app(settings), krc)) as c:
        assert c.post("/api/sim/wear", json={}).status_code == 401
        assert c.post("/api/sim/wear", json={}, headers={"Authorization": "Bearer t0k"}).status_code == 200
