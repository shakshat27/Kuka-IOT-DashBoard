"""Integration tests against the simulated KRC. These are the 'hardened' claims, each one tested."""

import asyncio
import time

import pytest
from asyncua import ua

from krc_twin.bridge import KrcBridge

from .conftest import wait_for


def connected(b: KrcBridge) -> bool:
    return b.conn.state == "connected" and all(
        b.values[f"joint.A{n}.position"].good for n in range(1, 7))


async def test_values_flow_with_status_units_and_device_info(settings, sim):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        snap = b.snapshot()
        assert snap["stale"] is False and snap["read_only"] is True
        assert snap["device"]["model"]["value"] == "KR 16-2 on KR C5 (simulated)"
        assert snap["device"]["components"] == ["Controller", "Robot", "SafetyController", "PowerTrains"]
        assert snap["connection"]["namespaces"]["robot"]["index"] == 8
        for j in snap["joints"]:
            assert j["position_deg"]["status"] == "Good"
            assert j["unit_from"] == "server"          # EngineeringUnits was read, not assumed
            assert j["within_limits"] is True
            assert j["motor_temperature_c"]["good"] is True
            assert isinstance(j["twin_rad"], float)
        # values actually move (subscription, not a single read)
        first = b.positions_deg()
        await asyncio.sleep(0.6)
        assert b.positions_deg() != first
    finally:
        await b.stop()


async def test_one_session_for_many_snapshots(settings, sim):
    """The prototype opened a session per HTTP request; the bridge must keep exactly one."""
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        for _ in range(200):
            b.snapshot()
        await asyncio.sleep(0.5)
        assert b.conn.sessions == 1
        assert len(sim._server.iserver.subscription_service.subscriptions) == 1
    finally:
        await b.stop()


async def test_wrong_password_is_reported_as_auth_error(settings, sim, monkeypatch):
    monkeypatch.setenv("KRC_OPCUA_PASSWORD", "wrong")
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.conn.last_error_kind is not None)
        assert b.conn.last_error_kind == "auth", b.conn.last_error
        assert "KRC_OPCUA_PASSWORD" in b.conn.last_error
        assert b.conn.state != "connected" and b.stale
    finally:
        await b.stop()


async def test_unreachable_controller_backs_off(settings):
    settings.controller.endpoint = "opc.tcp://127.0.0.1:1"  # nothing listens here
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.conn.attempts >= 3, timeout=15)
        assert b.conn.last_error_kind in ("unreachable", "timeout")
        assert b.snapshot()["stale"] is True
    finally:
        await b.stop()


async def test_server_loss_marks_stale_then_recovers(settings, sim):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        await sim.stop()                                # "pull the cable"
        await wait_for(lambda: b.stale, timeout=settings.controller.stale_after_s + 4)
        snap = b.snapshot()
        assert snap["stale"] is True
        # last known values are kept (and flagged stale), not wiped
        assert all(j["position_deg"]["value"] is not None for j in snap["joints"])
        await asyncio.sleep(1.0)
        await sim.start()
        await wait_for(lambda: b.conn.sessions >= 2 and not b.stale, timeout=15)
        t_reconnect = time.time()
        # values flow again on the new session (only moving axes notify: OPC UA reports changes)
        await wait_for(lambda: any(b.values[f"joint.A{n}.position"].received_at > t_reconnect
                                   for n in range(1, 7)), timeout=8)
    finally:
        await b.stop()


async def test_frozen_robot_is_not_stale(settings, sim):
    """A robot standing still sends no data changes; heartbeat liveness must keep it 'fresh'."""
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        sim.freeze()
        await asyncio.sleep(settings.controller.stale_after_s * 2.5)
        assert b.stale is False
    finally:
        sim.freeze(False)
        await b.stop()


async def test_bad_status_is_surfaced_not_swallowed(settings, sim):
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        sim.set_bad(3, "position", ua.StatusCodes.BadSensorFailure)
        await wait_for(lambda: not b.values["joint.A3.position"].good)
        snap = b.snapshot()
        a3 = snap["joints"][2]
        assert a3["position_deg"]["status"] == "BadSensorFailure"
        assert a3["twin_rad"] is None and a3["within_limits"] is None
        assert snap["joints"][0]["position_deg"]["good"] is True   # other axes unaffected
        sim.clear_bad()
        await wait_for(lambda: b.values["joint.A3.position"].good)
    finally:
        await b.stop()


async def test_node_map_mismatch_is_a_clear_error(settings, sim):
    settings.controller.endpoint = sim.endpoint
    settings.joints.position = "{robot};s=9999.NoSuch.A{n}.ActualPosition"
    settings.joints.motor_temperature = None
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: b.conn.last_error_kind is not None)
        assert b.conn.last_error_kind == "nodemap"
        assert "probe" in b.conn.last_error
    finally:
        await b.stop()


async def test_namespace_resolved_by_uri_when_known(settings, sim):
    settings.controller.endpoint = sim.endpoint
    settings.namespaces["robot"].uri = "urn:krc-twin:simulated:robot"
    settings.namespaces["robot"].fallback_index = 2   # wrong on purpose: uri must win
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        assert b.conn.namespaces["robot"] == {"index": 8, "resolved_by": "uri",
                                              "uri": "urn:krc-twin:simulated:robot"}
    finally:
        await b.stop()


@pytest.mark.parametrize("bad_unit", [False, True])
async def test_radian_server_values_are_normalised(settings, sim, bad_unit):
    """If a server says its positions are radians, the bridge converts to degrees."""
    settings.controller.endpoint = sim.endpoint
    b = KrcBridge(settings)
    await b.start()
    try:
        await wait_for(lambda: connected(b))
        if bad_unit:
            b.units["A1"] = "rad"
            sim.freeze()
            await asyncio.sleep(0.2)
            raw = b.values["joint.A1.position"].value
            b._on_value(b.node_map.signals["joint.A1.position"].node_id,
                        ua.DataValue(Value=ua.Variant(1.0, ua.VariantType.Double)))
            assert abs(b.values["joint.A1.position"].value - 57.29578) < 1e-3
            assert raw is not None
        else:
            assert b.units["A1"] == "deg"
    finally:
        sim.freeze(False)
        await b.stop()
