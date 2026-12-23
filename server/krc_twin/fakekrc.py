"""Simulated KRC and simulated vibration sensor, as real OPC UA servers.

FakeKrc serves:
  * exactly the node IDs observed on a real controller (docs/observed_nodes.md) at the same
    namespace indices, behind username authentication;
  * the OPC 40010-1 condition variables (ActualSpeed, ActualAcceleration, EffectiveLoadRate,
    BrakeReleased, the controller ParameterSet, SafetyStates, MotionDevice ParameterSet).
    These were never observed on hardware, so they sit at deliberately arbitrary numeric node
    IDs: the bridge must find them by their standard BrowseNames, as it will on a real KRC5.

FakeVibrationSensor stands in for an edge vibration sensor (e.g. an IO-Link sensor behind an
OPC UA gateway) that publishes 1 s feature values per gearbox: RMS velocity, peak, kurtosis.

Both are driven by one SimModel and are labelled as simulated everywhere they can be.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from asyncua import Server, ua
from asyncua.crypto.permission_rules import User, UserRole

from .sim_model import VIBRATION_AXES, SimModel, Wear, duration_string, pose_at

log = logging.getLogger(__name__)

ROBOT_NS_INDEX = 8
DEVICE_NS_INDEX = 7
ROBOT_NS_URI = "urn:krc-twin:simulated:robot"
DEVICE_NS_URI = "urn:krc-twin:simulated:device"
VIB_NS_URI = "urn:krc-twin:simulated:vibration"


class _Users:
    def __init__(self, username: str, password: str) -> None:
        self.username, self.password = username, password

    def get_user(self, iserver, username=None, password=None, certificate=None):  # noqa: ANN001
        if username == self.username and password == self.password:
            return User(role=UserRole.User, name=username)
        return None


@dataclass
class FaultState:
    frozen: bool = False
    bad: dict | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _Writer:
    """Server-side value updates (the simulator owns its address space)."""

    def __init__(self, server: Server) -> None:
        self.server = server

    async def put(self, node, value, vtype: ua.VariantType, code: ua.StatusCode | None = None) -> None:  # noqa: ANN001
        now = _now()
        dv = ua.DataValue(Value=ua.Variant(value, vtype), StatusCode=code or ua.StatusCode(ua.StatusCodes.Good),
                          SourceTimestamp=now, ServerTimestamp=now)
        await self.server.write_attribute_value(node.nodeid, dv)


class FakeKrc:
    def __init__(self, host: str = "127.0.0.1", port: int = 4840, username: str = "OpcUaOperator",
                 password: str = "kuka", rate_hz: float = 50.0, motion: bool = True, seed: int = 0,
                 model: SimModel | None = None) -> None:
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.rate_hz, self.motion = rate_hz, motion
        self.faults = FaultState(bad={})
        self.model = model or SimModel(seed=seed)
        self._server: Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._last = time.monotonic()
        self.n: dict[str, object] = {}   # key -> node
        self.started_at = _now()

    @property
    def endpoint(self) -> str:
        return f"opc.tcp://{self.host}:{self.port}"

    @property
    def running(self) -> bool:
        return self._server is not None

    def add_wear(self, wear: Wear) -> None:
        wear.start_s = self.model.s.t + wear.start_s
        self.model.wear.append(wear)

    def clear_wear(self) -> None:
        self.model.wear.clear()

    async def start(self) -> None:
        if self._server is not None:
            return
        server = Server(user_manager=_Users(self.username, self.password))
        await server.init()
        server.set_endpoint(f"opc.tcp://{self.host}:{self.port}/")
        server.set_server_name("Simulated KRC (krc-twin) - NOT A REAL CONTROLLER")
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        server.set_security_IDs(["Username"])

        idx = await server.register_namespace("urn:krc-twin:simulated:placeholder:2")
        while idx < DEVICE_NS_INDEX - 1:
            idx = await server.register_namespace(f"urn:krc-twin:simulated:placeholder:{idx + 1}")
        dev_ns = await server.register_namespace(DEVICE_NS_URI)
        rob_ns = await server.register_namespace(ROBOT_NS_URI)
        assert (dev_ns, rob_ns) == (DEVICE_NS_INDEX, ROBOT_NS_INDEX), (dev_ns, rob_ns)

        objects = server.nodes.objects
        n = self.n
        # Arbitrary ids for the never-observed 40010 variables (bridge must not rely on them).
        next_id = iter(range(900_000, 999_999))

        def q(name: str, ns: int) -> ua.QualifiedName:
            return ua.QualifiedName(name, ns)

        async def var(parent, name, value, vtype, ns, nodeid=None):  # noqa: ANN001, ANN202
            return await parent.add_variable(nodeid or ua.NodeId(next(next_id), ns), q(name, ns), value, varianttype=vtype)

        async def obj(parent, name, ns, nodeid=None):  # noqa: ANN001, ANN202
            return await parent.add_object(nodeid or ua.NodeId(next(next_id), ns), q(name, ns))

        # --- device information (ns=7, observed numeric ids) ---
        dev = await objects.add_object(ua.NodeId(19000, dev_ns), q("DeviceSet", dev_ns))
        await dev.add_variable(ua.NodeId(19093, dev_ns), q("Manufacturer", dev_ns), ua.LocalizedText("KUKA (simulated)"))
        await dev.add_variable(ua.NodeId(19095, dev_ns), q("Model", dev_ns), ua.LocalizedText("KR 16-2 on KR C5 (simulated)"))
        await dev.add_variable(ua.NodeId(19108, dev_ns), q("CurrentUserLevel", dev_ns), "Operator (simulated)")
        comps = await dev.add_folder(ua.NodeId(5102, dev_ns), q("Components", dev_ns))
        controller = await comps.add_object(ua.NodeId(5200, dev_ns), q("Controller", dev_ns))
        for i, name in enumerate(["Robot", "SafetyController", "PowerTrains"], start=1):
            await comps.add_object(ua.NodeId(5200 + i, dev_ns), q(name, dev_ns))

        # controller ParameterSet (OPC 40010-1 ControllerType, all optional)
        cps = await obj(controller, "ParameterSet", dev_ns)
        s = self.model.s
        n["TotalPowerOnTime"] = await var(cps, "TotalPowerOnTime", duration_string(s.power_on_s), ua.VariantType.String, dev_ns)
        n["StartUpTime"] = await var(cps, "StartUpTime", self.started_at, ua.VariantType.DateTime, dev_ns)
        n["UpsState"] = await var(cps, "UpsState", "OK (simulated)", ua.VariantType.String, dev_ns)
        n["TotalEnergyConsumption"] = await var(cps, "TotalEnergyConsumption", s.energy_kwh, ua.VariantType.Double, dev_ns)
        n["CabinetFanSpeed"] = await var(cps, "CabinetFanSpeed", s.cabinet_fan_rpm, ua.VariantType.Double, dev_ns)
        n["CPUFanSpeed"] = await var(cps, "CPUFanSpeed", s.cpu_fan_rpm, ua.VariantType.Double, dev_ns)
        n["InputVoltage"] = await var(cps, "InputVoltage", 400.0, ua.VariantType.Double, dev_ns)
        n["Temperature"] = await var(cps, "Temperature", s.cabinet_temp, ua.VariantType.Double, dev_ns)
        safety = await obj(controller, "SafetyStates", dev_ns)
        sps = await obj(safety, "ParameterSet", dev_ns)
        n["OperationalMode"] = await var(sps, "OperationalMode", 3, ua.VariantType.Int32, dev_ns)  # AUTOMATIC
        n["EmergencyStop"] = await var(sps, "EmergencyStop", False, ua.VariantType.Boolean, dev_ns)
        n["ProtectiveStop"] = await var(sps, "ProtectiveStop", False, ua.VariantType.Boolean, dev_ns)

        # --- robot data (ns=8, observed string ids) ---
        def sid(x: str) -> ua.NodeId:
            return ua.NodeId(f"5001.{x}", rob_ns)

        robot = await objects.add_object(sid("Robot"), q("Robot", rob_ns))
        mps = await obj(robot, "ParameterSet", rob_ns)
        n["SpeedOverride"] = await var(mps, "SpeedOverride", 100.0, ua.VariantType.Double, rob_ns)
        n["InControl"] = await var(mps, "InControl", True, ua.VariantType.Boolean, rob_ns)
        n["OnPath"] = await var(mps, "OnPath", True, ua.VariantType.Boolean, rob_ns)
        axes = await robot.add_object(sid("Robot.Axes"), q("Axes", rob_ns))
        trains = await robot.add_object(sid("Robot.PowerTrains"), q("PowerTrains", rob_ns))
        eu_deg = ua.EUInformation(NamespaceUri="http://www.opcfoundation.org/UA/units/un/cefact",
                                  UnitId=17476, DisplayName=ua.LocalizedText("°"), Description=ua.LocalizedText("degree"))
        for a in range(1, 7):
            ax = await axes.add_object(sid(f"Robot.Axes.A{a}"), q(f"A{a}", rob_ns))
            ps = await ax.add_object(sid(f"Robot.Axes.A{a}.ParameterSet"), q("ParameterSet", rob_ns))
            pos = await ps.add_variable(sid(f"Robot.Axes.A{a}.ParameterSet.ActualPosition"), q("ActualPosition", rob_ns),
                                        float(s.q[a - 1]), varianttype=ua.VariantType.Double)
            await pos.add_property(ua.NodeId(f"5001.Robot.Axes.A{a}.ParameterSet.ActualPosition.EngineeringUnits", rob_ns),
                                   ua.QualifiedName("EngineeringUnits", 0), eu_deg)
            n[f"pos{a}"] = pos
            n[f"speed{a}"] = await var(ps, "ActualSpeed", 0.0, ua.VariantType.Double, rob_ns)
            n[f"accel{a}"] = await var(ps, "ActualAcceleration", 0.0, ua.VariantType.Double, rob_ns)
            pt = await trains.add_object(sid(f"Robot.PowerTrains.PTA{a}"), q(f"PTA{a}", rob_ns))
            motor = await pt.add_object(sid(f"Robot.PowerTrains.PTA{a}.Motor_1"), q("Motor_1", rob_ns))
            mps_ = await motor.add_object(sid(f"Robot.PowerTrains.PTA{a}.Motor_1.ParameterSet"), q("ParameterSet", rob_ns))
            n[f"temp{a}"] = await mps_.add_variable(
                sid(f"Robot.PowerTrains.PTA{a}.Motor_1.ParameterSet.MotorTemperature"), q("MotorTemperature", rob_ns),
                float(s.temp[a - 1]), varianttype=ua.VariantType.Double)
            n[f"load{a}"] = await var(mps_, "EffectiveLoadRate", 0, ua.VariantType.UInt16, rob_ns)
            n[f"brake{a}"] = await var(mps_, "BrakeReleased", True, ua.VariantType.Boolean, rob_ns)

        await server.start()
        self._server = server
        self._w = _Writer(server)
        self._last = time.monotonic()
        self._task = asyncio.create_task(self._run(), name="fakekrc-sim")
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

    def set_bad(self, axis: int, quantity: str = "position", code: int = ua.StatusCodes.BadSensorFailure) -> None:
        self.faults.bad[f"{quantity}.{axis}"] = ua.StatusCode(code)

    def clear_bad(self) -> None:
        self.faults.bad.clear()

    async def _run(self) -> None:
        dt = 1.0 / self.rate_hz
        slow = 0
        while True:
            await asyncio.sleep(dt)
            if self.faults.frozen:
                continue
            now = time.monotonic()
            step = min(now - self._last, 0.5)
            self._last = now
            s = self.model.step(max(step, 1e-3), frozen=not self.motion)
            w = self._w
            D = ua.VariantType.Double
            for a in range(1, 7):
                await w.put(self.n[f"pos{a}"], float(s.q[a - 1]), D, self.faults.bad.get(f"position.{a}"))
                await w.put(self.n[f"speed{a}"], float(s.speed[a - 1]), D)
                await w.put(self.n[f"accel{a}"], float(s.accel[a - 1]), D)
                temp = s.temp[a - 1] + self.model.rng.uniform(-0.05, 0.05)
                await w.put(self.n[f"temp{a}"], float(temp), D, self.faults.bad.get(f"motor_temperature.{a}"))
            slow += 1
            if slow >= int(self.rate_hz):  # once a second: slow-changing condition data
                slow = 0
                for a in range(1, 7):
                    await w.put(self.n[f"load{a}"], int(round(s.load_rate[a - 1])), ua.VariantType.UInt16)
                await w.put(self.n["CabinetFanSpeed"], float(s.cabinet_fan_rpm), D)
                await w.put(self.n["CPUFanSpeed"], float(s.cpu_fan_rpm), D)
                await w.put(self.n["Temperature"], float(s.cabinet_temp), D)
                await w.put(self.n["TotalEnergyConsumption"], float(s.energy_kwh), D)
                await w.put(self.n["TotalPowerOnTime"], duration_string(s.power_on_s), ua.VariantType.String)


class FakeVibrationSensor:
    """An edge vibration sensor per monitored gearbox, publishing 1 s feature values (anonymous access)."""

    def __init__(self, model: SimModel, host: str = "127.0.0.1", port: int = 4841) -> None:
        self.model, self.host, self.port = model, host, port
        self._server: Server | None = None
        self._task: asyncio.Task[None] | None = None
        self.nodes: dict[str, object] = {}

    @property
    def endpoint(self) -> str:
        return f"opc.tcp://{self.host}:{self.port}"

    async def start(self) -> None:
        if self._server is not None:
            return
        server = Server()
        await server.init()
        server.set_endpoint(f"opc.tcp://{self.host}:{self.port}/")
        server.set_server_name("Simulated vibration sensors (krc-twin) - NOT REAL SENSORS")
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        ns = await server.register_namespace(VIB_NS_URI)
        root = await server.nodes.objects.add_folder(ua.NodeId("VibrationSensors", ns), ua.QualifiedName("VibrationSensors", ns))
        for a in VIBRATION_AXES:
            sensor = await root.add_object(ua.NodeId(f"A{a}Gearbox", ns), ua.QualifiedName(f"A{a}Gearbox", ns))
            for feat in ("v_rms", "a_peak", "kurtosis"):
                self.nodes[f"{feat}{a}"] = await sensor.add_variable(
                    ua.NodeId(f"A{a}Gearbox.{feat}", ns), ua.QualifiedName(feat, ns), 0.0, varianttype=ua.VariantType.Double)
        await server.start()
        self._server = server
        self._w = _Writer(server)
        self._task = asyncio.create_task(self._run(), name="fake-vibration")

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

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            s = self.model.s
            for a in VIBRATION_AXES:
                if a not in s.vib_rms:
                    continue
                await self._w.put(self.nodes[f"v_rms{a}"], float(s.vib_rms[a]), ua.VariantType.Double)
                await self._w.put(self.nodes[f"a_peak{a}"], float(s.vib_peak[a]), ua.VariantType.Double)
                await self._w.put(self.nodes[f"kurtosis{a}"], float(s.vib_kurtosis[a]), ua.VariantType.Double)


class SimRig:
    """Simulated controller + vibration sensors sharing one model; start/stop together."""

    def __init__(self, krc: FakeKrc, vibration: FakeVibrationSensor | None) -> None:
        self.krc, self.vibration = krc, vibration

    async def start(self) -> None:
        await self.krc.start()
        if self.vibration:
            await self.vibration.start()

    async def stop(self) -> None:
        if self.vibration:
            await self.vibration.stop()
        await self.krc.stop()


async def serve_forever(host: str, port: int, username: str, password: str, chaos: bool = False,
                        vib_port: int | None = 4841) -> None:
    sim = FakeKrc(host=host, port=port, username=username, password=password)
    vib = FakeVibrationSensor(sim.model, host=host, port=vib_port) if vib_port else None
    rig = SimRig(sim, vib)
    await rig.start()
    print(f"Simulated KRC on {sim.endpoint} (user {username!r})"
          + (f"; simulated vibration sensors on {vib.endpoint}" if vib else "") + "  (Ctrl+C to stop)")
    try:
        while True:
            await asyncio.sleep(20 if chaos else 3600)
            if chaos:
                print("chaos: dropping the controller for 5 s")
                await sim.stop()
                await asyncio.sleep(5)
                await sim.start()
    finally:
        await rig.stop()


__all__ = ["FakeKrc", "FakeVibrationSensor", "SimRig", "Wear", "pose_at", "serve_forever"]
