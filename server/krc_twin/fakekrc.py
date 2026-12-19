"""A simulated KRC OPC UA server.

It serves exactly the node ids observed on a real controller (docs/observed_nodes.md), at the
same namespace indices, behind username authentication, and moves the six axes through a smooth,
limit-respecting pick-and-place cycle with a simple motor thermal model.

Everything it reports is clearly labelled as simulated. It also supports fault injection for
tests and demos: freeze all values, mark a signal Bad, or kill and restart the whole server
(the software equivalent of pulling the network cable).
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from asyncua import Server, ua
from asyncua.crypto.permission_rules import User, UserRole

log = logging.getLogger(__name__)

ROBOT_NS_INDEX = 8
DEVICE_NS_INDEX = 7
ROBOT_NS_URI = "urn:krc-twin:simulated:robot"
DEVICE_NS_URI = "urn:krc-twin:simulated:device"

# Waypoints in controller degrees (A1..A6), all well inside KR 6 R900 limits.
WAYPOINTS = [
    (0, -90, 90, 0, 0, 0),         # home
    (35, -60, 100, 0, -40, 20),    # above pick
    (35, -45, 105, 0, -60, 20),    # pick
    (35, -70, 95, 10, -30, 60),    # lift
    (-40, -65, 100, -10, -35, -45),  # above place
    (-40, -50, 108, -10, -58, -45),  # place
    (-40, -75, 92, 0, -20, 0),     # retreat
]
SEGMENT_S = 2.5
DWELL_S = 0.4


class _Users:
    def __init__(self, username: str, password: str) -> None:
        self.username, self.password = username, password

    def get_user(self, iserver, username=None, password=None, certificate=None):  # noqa: ANN001
        if username == self.username and password == self.password:
            return User(role=UserRole.User, name=username)
        return None


def _min_jerk(s: float) -> float:
    s = min(max(s, 0.0), 1.0)
    return 10 * s**3 - 15 * s**4 + 6 * s**5


def pose_at(t: float) -> list[float]:
    """Deterministic joint pose (deg) at time t for the looping cycle."""
    n = len(WAYPOINTS)
    period = SEGMENT_S + DWELL_S
    k = int(t // period) % n
    local = t % period
    a, b = WAYPOINTS[k], WAYPOINTS[(k + 1) % n]
    s = _min_jerk(local / SEGMENT_S)
    return [qa + (qb - qa) * s for qa, qb in zip(a, b)]


@dataclass
class FaultState:
    frozen: bool = False
    bad: dict[str, ua.StatusCode] | None = None


class FakeKrc:
    def __init__(self, host: str = "127.0.0.1", port: int = 4840, username: str = "OpcUaOperator",
                 password: str = "kuka", rate_hz: float = 50.0, motion: bool = True, seed: int = 0) -> None:
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.rate_hz, self.motion = rate_hz, motion
        self.faults = FaultState(bad={})
        self._rng = random.Random(seed)
        self._server: Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._t0 = time.monotonic()
        self._temps = [32.0] * 6
        self.pos_nodes: list = []
        self.temp_nodes: list = []

    @property
    def endpoint(self) -> str:
        return f"opc.tcp://{self.host}:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    async def start(self) -> None:
        if self._server is not None:
            return
        server = Server(user_manager=_Users(self.username, self.password))
        await server.init()
        server.set_endpoint(f"opc.tcp://{self.host}:{self.port}/")
        server.set_server_name("Simulated KRC (krc-twin) - NOT A REAL CONTROLLER")
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        server.set_security_IDs(["Username"])

        # Reproduce the observed namespace indices: fill 2..6 with placeholders.
        idx = await server.register_namespace("urn:krc-twin:simulated:placeholder:2")
        while idx < DEVICE_NS_INDEX - 1:
            idx = await server.register_namespace(f"urn:krc-twin:simulated:placeholder:{idx + 1}")
        dev_ns = await server.register_namespace(DEVICE_NS_URI)
        rob_ns = await server.register_namespace(ROBOT_NS_URI)
        assert (dev_ns, rob_ns) == (DEVICE_NS_INDEX, ROBOT_NS_INDEX), (dev_ns, rob_ns)

        objects = server.nodes.objects
        # --- device information (ns=7, numeric ids) ---
        dev = await objects.add_object(ua.NodeId(19000, dev_ns), ua.QualifiedName("DeviceSet", dev_ns))
        await dev.add_variable(ua.NodeId(19093, dev_ns), ua.QualifiedName("Manufacturer", dev_ns),
                               ua.LocalizedText("KUKA (simulated)"))
        await dev.add_variable(ua.NodeId(19095, dev_ns), ua.QualifiedName("Model", dev_ns),
                               ua.LocalizedText("KR 6 R900 sixx (simulated)"))
        await dev.add_variable(ua.NodeId(19108, dev_ns), ua.QualifiedName("CurrentUserLevel", dev_ns),
                               "Operator (simulated)")
        comps = await dev.add_folder(ua.NodeId(5102, dev_ns), ua.QualifiedName("Components", dev_ns))
        for i, name in enumerate(["Controller", "Robot", "SafetyController", "PowerTrains"]):
            await comps.add_object(ua.NodeId(5200 + i, dev_ns), ua.QualifiedName(name, dev_ns))

        # --- robot data (ns=8, string ids) ---
        def sid(s: str) -> ua.NodeId:
            return ua.NodeId(f"5001.{s}", rob_ns)

        robot = await objects.add_object(sid("Robot"), ua.QualifiedName("Robot", rob_ns))
        axes = await robot.add_object(sid("Robot.Axes"), ua.QualifiedName("Axes", rob_ns))
        trains = await robot.add_object(sid("Robot.PowerTrains"), ua.QualifiedName("PowerTrains", rob_ns))
        eu_deg = ua.EUInformation(NamespaceUri="http://www.opcfoundation.org/UA/units/un/cefact",
                                  UnitId=17476, DisplayName=ua.LocalizedText("°"),
                                  Description=ua.LocalizedText("degree"))
        home = pose_at(0.0)
        self.pos_nodes, self.temp_nodes = [], []
        for n in range(1, 7):
            ax = await axes.add_object(sid(f"Robot.Axes.A{n}"), ua.QualifiedName(f"A{n}", rob_ns))
            ps = await ax.add_object(sid(f"Robot.Axes.A{n}.ParameterSet"), ua.QualifiedName("ParameterSet", rob_ns))
            pos = await ps.add_variable(sid(f"Robot.Axes.A{n}.ParameterSet.ActualPosition"),
                                        ua.QualifiedName("ActualPosition", rob_ns), float(home[n - 1]),
                                        varianttype=ua.VariantType.Double)
            await pos.add_property(ua.NodeId(f"5001.Robot.Axes.A{n}.ParameterSet.ActualPosition.EngineeringUnits", rob_ns),
                                   ua.QualifiedName("EngineeringUnits", 0), eu_deg)
            pt = await trains.add_object(sid(f"Robot.PowerTrains.PTA{n}"), ua.QualifiedName(f"PTA{n}", rob_ns))
            motor = await pt.add_object(sid(f"Robot.PowerTrains.PTA{n}.Motor_1"), ua.QualifiedName("Motor_1", rob_ns))
            mps = await motor.add_object(sid(f"Robot.PowerTrains.PTA{n}.Motor_1.ParameterSet"),
                                         ua.QualifiedName("ParameterSet", rob_ns))
            temp = await mps.add_variable(sid(f"Robot.PowerTrains.PTA{n}.Motor_1.ParameterSet.MotorTemperature"),
                                          ua.QualifiedName("MotorTemperature", rob_ns), float(self._temps[n - 1]),
                                          varianttype=ua.VariantType.Double)
            self.pos_nodes.append(pos)
            self.temp_nodes.append(temp)

        await server.start()
        self._server = server
        self._task = asyncio.create_task(self._run(), name="fakekrc-motion")
        log.info("simulated KRC listening on %s", self.endpoint)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        server, self._server = self._server, None
        if server is not None:
            await server.stop()

    async def restart(self) -> None:
        await self.stop()
        await self.start()

    # --- fault injection ---
    def freeze(self, on: bool = True) -> None:
        self.faults.frozen = on

    def set_bad(self, axis: int, quantity: str = "position",
                code: int = ua.StatusCodes.BadSensorFailure) -> None:
        self.faults.bad[f"{quantity}.{axis}"] = ua.StatusCode(code)

    def clear_bad(self) -> None:
        self.faults.bad.clear()

    # --- simulation loop ---
    async def _run(self) -> None:
        dt = 1.0 / self.rate_hz
        prev = pose_at(0.0)
        while True:
            await asyncio.sleep(dt)
            if self.faults.frozen:
                continue
            t = time.monotonic() - self._t0
            q = pose_at(t) if self.motion else prev
            for i in range(6):
                speed = abs(q[i] - prev[i]) / dt  # deg/s
                # first-order thermal model: heating with speed, cooling towards 30 °C ambient
                self._temps[i] += dt * (0.02 * speed - 0.01 * (self._temps[i] - 30.0))
                await self._write(self.pos_nodes[i], q[i], f"position.{i + 1}")
                noise = self._rng.uniform(-0.05, 0.05)
                await self._write(self.temp_nodes[i], self._temps[i] + noise, f"motor_temperature.{i + 1}")
            prev = q

    async def _write(self, node, value: float, key: str) -> None:  # noqa: ANN001
        code = self.faults.bad.get(key, ua.StatusCode(ua.StatusCodes.Good))
        now = datetime.now(timezone.utc)
        dv = ua.DataValue(Value=ua.Variant(float(value), ua.VariantType.Double), StatusCode=code,
                          SourceTimestamp=now, ServerTimestamp=now)
        await self._server.write_attribute_value(node.nodeid, dv)


async def serve_forever(host: str, port: int, username: str, password: str, chaos: bool = False) -> None:
    sim = FakeKrc(host=host, port=port, username=username, password=password)
    await sim.start()
    print(f"Simulated KRC on {sim.endpoint}  (user {username!r}; Ctrl+C to stop)")
    try:
        while True:
            await asyncio.sleep(20 if chaos else 3600)
            if chaos:
                print("chaos: dropping the server for 5 s")
                await sim.stop()
                await asyncio.sleep(5)
                await sim.start()
    finally:
        await sim.stop()
