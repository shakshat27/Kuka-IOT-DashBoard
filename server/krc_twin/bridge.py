"""The OPC UA side: one persistent, read-only session to the controller.

Design points (each of these was a real flaw in the 2025 prototype):

* One session for the life of the process, not one per HTTP request. Controllers have few
  session slots and opening one every two seconds per browser tab exhausts them.
* Values arrive through a subscription (monitored items), not polling.
* Every value keeps its OPC UA StatusCode and timestamps. A Bad value is shown as Bad, never
  silently turned into ``None`` or a number.
* Liveness comes from a heartbeat read of the server clock. Robot values only change on motion,
  so "no new value for 3 s" means "robot is still", not "data is stale".
* On any failure the session is torn down and rebuilt with exponential backoff and jitter, and
  namespaces are resolved again (a controller reboot may renumber them).
* Read-only: this module only connects, reads, browses and subscribes. There is no code path that
  writes a value or calls a method on the controller; ``tests/test_readonly.py`` enforces that.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from dataclasses import dataclass, field
from typing import Any

from asyncua import Client, ua

from .config import Settings
from .nodemap import NodeMapError, ResolvedNodeMap, build_node_map, joint_names
from .profile import RobotProfile, load_profile

log = logging.getLogger(__name__)

SERVER_CURRENT_TIME = ua.NodeId(ua.ObjectIds.Server_ServerStatus_CurrentTime)

# UNECE common codes used in OPC UA EUInformation.UnitId
_UNIT_IDS = {17476: "deg", 4405297: "rad"}
_UNIT_TEXT = {"°": "deg", "deg": "deg", "degree": "deg", "degrees": "deg", "rad": "rad", "radian": "rad"}


@dataclass
class SignalValue:
    value: Any = None
    good: bool = False
    status: str = "NoData"
    source_ts: float | None = None
    server_ts: float | None = None
    received_at: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {"value": self.value, "good": self.good, "status": self.status,
                "source_ts": self.source_ts, "received_at": self.received_at}


@dataclass
class ConnectionInfo:
    state: str = "idle"                 # idle | connecting | connected | backoff | stopped
    endpoint: str = ""
    connected_since: float | None = None
    last_alive: float | None = None
    last_error: str | None = None
    last_error_kind: str | None = None  # auth | unreachable | timeout | nodemap | protocol
    attempts: int = 0
    sessions: int = 0
    next_retry_in_s: float | None = None
    namespaces: dict[str, Any] = field(default_factory=dict)


def _ts(dt: Any) -> float | None:
    try:
        return dt.timestamp() if dt is not None else None
    except Exception:
        return None


def _plain(v: Any) -> Any:
    if isinstance(v, ua.LocalizedText):
        return v.Text
    if isinstance(v, ua.QualifiedName):
        return v.Name
    if isinstance(v, (int, float, str, bool)) or v is None:
        if isinstance(v, float) and not math.isfinite(v):
            return None
        return v
    return str(v)


def classify_error(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc)
    if any(k in name or k in text for k in ("BadUserAccessDenied", "BadIdentityToken", "BadUserSignature")):
        return "auth"
    if isinstance(exc, NodeMapError):
        return "nodemap"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, (ConnectionError, OSError)):
        return "unreachable"
    return "protocol"


_HINTS = {
    "auth": "authentication rejected: check the KRC_OPCUA_USER / KRC_OPCUA_PASSWORD environment variables",
    "unreachable": "controller unreachable: check network, endpoint address and that the OPC UA option is running",
    "timeout": "controller did not answer in time",
    "nodemap": "node map does not match this server: run `krc-twin probe` and fix the profile",
}


class _Handler:
    def __init__(self, bridge: "KrcBridge") -> None:
        self.bridge = bridge

    def datachange_notification(self, node: Any, val: Any, data: Any) -> None:
        dv = data.monitored_item.Value
        self.bridge._on_value(node.nodeid.to_string(), dv)

    def status_change_notification(self, status: Any) -> None:
        code = getattr(status, "Status", None)
        if code is not None and not ua.StatusCode(code.value if hasattr(code, "value") else code).is_good():
            log.warning("subscription status change: %s", code)
            self.bridge._lost.set()


class KrcBridge:
    def __init__(self, settings: Settings, profile: RobotProfile | None = None) -> None:
        self.settings = settings
        self.profile = profile or load_profile(settings.robot_profile)
        self.joints = joint_names(settings.joints.count)
        if [j.name for j in self.profile.joints] != self.joints:
            raise ValueError(f"profile {self.profile.id} joints {[j.name for j in self.profile.joints]} "
                             f"do not match controller joints {self.joints}")
        self.conn = ConnectionInfo(endpoint=settings.controller.endpoint)
        self.values: dict[str, SignalValue] = {}
        self.device: dict[str, Any] = {}
        self.units: dict[str, str] = {}       # joint -> "deg"/"rad" (as delivered by the server)
        self.unit_source: dict[str, str] = {}  # joint -> "server" | "default"
        self.node_map: ResolvedNodeMap | None = None
        self._by_node: dict[str, str] = {}
        self._lost = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._client: Client | None = None
        self.seq = 0
        for name in self.joints:
            self.values[f"joint.{name}.position"] = SignalValue()
            if settings.joints.motor_temperature:
                self.values[f"joint.{name}.motor_temperature"] = SignalValue()

    # ---------------- lifecycle ----------------

    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._supervise(), name="krc-bridge")

    async def stop(self) -> None:
        self._stop.set()
        self._lost.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        await self._teardown()
        self.conn.state = "stopped"

    async def _supervise(self) -> None:
        c = self.settings.controller
        delay = c.reconnect_min_s
        while not self._stop.is_set():
            self.conn.attempts += 1
            self.conn.state = "connecting"
            self.conn.next_retry_in_s = None
            started = time.monotonic()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - every failure must lead to a reconnect
                kind = classify_error(exc)
                self.conn.last_error_kind = kind
                self.conn.last_error = f"{_HINTS.get(kind, 'error')}: {type(exc).__name__}: {exc}"
                log.warning("session ended: %s", self.conn.last_error)
            finally:
                await self._teardown()
                self.conn.connected_since = None
            if self._stop.is_set():
                break
            if time.monotonic() - started > 10:   # a session that held for a while resets the backoff
                delay = c.reconnect_min_s
            wait = delay * (0.8 + 0.4 * random.random())
            self.conn.state = "backoff"
            self.conn.next_retry_in_s = round(wait, 2)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, c.reconnect_max_s)

    async def _teardown(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=2)
            except Exception:
                try:
                    client.disconnect_socket()
                except Exception:
                    pass
        if self.conn.state == "connected":
            self.conn.state = "connecting"

    # ---------------- one session ----------------

    def _make_client(self) -> Client:
        c = self.settings.controller
        client = Client(c.endpoint, timeout=c.connect_timeout_s)
        client.session_timeout = int(c.session_timeout_s * 1000)
        client.name = "krc-twin (read-only)"
        if c.username:
            client.set_user(c.username)
        if c.password:
            client.set_password(c.password)
        return client

    async def _session(self) -> None:
        c = self.settings.controller
        self._lost.clear()
        client = self._make_client()
        self._client = client
        if c.security and c.security != "None":
            await client.set_security_string(c.security)
        await asyncio.wait_for(client.connect(), timeout=c.connect_timeout_s * 2)

        ns_array = await client.get_namespace_array()
        nm = build_node_map(self.settings, ns_array)
        self.node_map = nm
        self.conn.namespaces = {
            name: {"index": nm.namespace_indices[name], "resolved_by": nm.resolution[name],
                   "uri": ns_array[nm.namespace_indices[name]]}
            for name in nm.namespace_indices
        }
        self._by_node = {s.node_id: s.key for s in nm.subscribed}

        await self._read_static(client, nm)
        await self._read_units(client, nm)

        sub = await client.create_subscription(
            ua.CreateSubscriptionParameters(
                RequestedPublishingInterval=c.publishing_interval_ms,
                RequestedLifetimeCount=max(30, int(c.stale_after_s * 1000 / c.publishing_interval_ms) * 3),
                RequestedMaxKeepAliveCount=max(3, int(c.heartbeat_interval_s * 1000 / c.publishing_interval_ms)),
                MaxNotificationsPerPublish=0, PublishingEnabled=True, Priority=0),
            _Handler(self))
        nodes = [client.get_node(s.node_id) for s in nm.subscribed]
        results = await sub.subscribe_data_change(nodes, sampling_interval=c.sampling_interval_ms)
        failed = 0
        for spec, res in zip(nm.subscribed, results):
            if isinstance(res, ua.StatusCode):
                failed += 1
                self.values[spec.key] = SignalValue(good=False, status=f"SubscribeFailed:{res.name}",
                                                    received_at=time.time())
        if failed == len(nm.subscribed):
            raise NodeMapError("no monitored item could be created; node ids do not exist on this server")

        self.conn.state = "connected"
        self.conn.sessions += 1
        self.conn.connected_since = time.time()
        self.conn.last_alive = time.time()
        self.conn.last_error = None if failed == 0 else f"{failed} signal(s) could not be subscribed"
        self.conn.last_error_kind = None if failed == 0 else "nodemap"
        log.info("connected to %s (namespaces %s)", c.endpoint, self.conn.namespaces)

        server_time = client.get_node(SERVER_CURRENT_TIME)
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._lost.wait(), timeout=c.heartbeat_interval_s)
            except asyncio.TimeoutError:
                pass
            if self._lost.is_set():
                raise ConnectionError("subscription reported connection loss")
            await asyncio.wait_for(server_time.read_value(), timeout=c.heartbeat_interval_s * 2)
            self.conn.last_alive = time.time()

    async def _read_static(self, client: Client, nm: ResolvedNodeMap) -> None:
        dev: dict[str, Any] = {}
        for spec in nm.static:
            try:
                dv = await client.get_node(spec.node_id).read_data_value()
                dev[spec.quantity] = {"value": _plain(dv.Value.Value), "good": dv.StatusCode.is_good(),
                                      "status": dv.StatusCode.name}
            except Exception as exc:  # one bad device node must not kill the session
                dev[spec.quantity] = {"value": None, "good": False, "status": type(exc).__name__}
        comps: list[str] = []
        if nm.components_folder:
            try:
                for child in await client.get_node(nm.components_folder).get_children():
                    comps.append(_plain(await child.read_display_name()))
            except Exception as exc:
                log.info("components folder not browsable: %s", exc)
        dev["components"] = comps
        self.device = dev

    async def _read_units(self, client: Client, nm: ResolvedNodeMap) -> None:
        default = self.settings.joints.default_position_unit
        for name in self.joints:
            spec = nm.signals[f"joint.{name}.position"]
            unit, source = default, "default"
            try:
                for prop in await client.get_node(spec.node_id).get_properties():
                    if (await prop.read_browse_name()).Name == "EngineeringUnits":
                        eu = await prop.read_value()
                        u = _UNIT_IDS.get(getattr(eu, "UnitId", None)) or _UNIT_TEXT.get(
                            (getattr(getattr(eu, "DisplayName", None), "Text", "") or "").strip().lower())
                        if u:
                            unit, source = u, "server"
                        break
            except Exception as exc:
                log.debug("no EngineeringUnits for %s: %s", spec.node_id, exc)
            self.units[name], self.unit_source[name] = unit, source

    # ---------------- data path ----------------

    def _on_value(self, node_id: str, dv: ua.DataValue) -> None:
        key = self._by_node.get(node_id)
        if key is None:
            return
        now = time.time()
        code = dv.StatusCode if dv.StatusCode is not None else ua.StatusCode()
        raw = dv.Value.Value if dv.Value is not None else None
        val = _plain(raw)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            # A numeric signal that is not a number is never Good, whatever the StatusCode says.
            good = False
            status = code.name if not code.is_good() else f"UnexpectedType:{type(raw).__name__}"
            val = None
        else:
            good = code.is_good()
            status = code.name
            if key.endswith(".position") and self.units.get(key.split(".")[1]) == "rad":
                val = math.degrees(val)
        self.values[key] = SignalValue(value=val, good=good, status=status,
                                       source_ts=_ts(dv.SourceTimestamp), server_ts=_ts(dv.ServerTimestamp),
                                       received_at=now)
        self.conn.last_alive = now

    # ---------------- views ----------------

    @property
    def stale(self) -> bool:
        if self.conn.state != "connected" or self.conn.last_alive is None:
            return True
        return time.time() - self.conn.last_alive > self.settings.controller.stale_after_s

    def positions_deg(self) -> list[float | None]:
        out = []
        for name in self.joints:
            v = self.values[f"joint.{name}.position"]
            out.append(v.value if v.good else None)
        return out

    def snapshot(self) -> dict[str, Any]:
        self.seq += 1
        now = time.time()
        stale = self.stale
        joints = []
        for jc in self.profile.joints:
            pos = self.values[f"joint.{jc.name}.position"]
            temp = self.values.get(f"joint.{jc.name}.motor_temperature")
            deg = pos.value if pos.good else None
            joints.append({
                "name": jc.name,
                "position_deg": pos.to_json(),
                "twin_rad": jc.to_twin_rad(deg) if deg is not None else None,
                "within_limits": jc.within_limits(deg) if deg is not None else None,
                "limits_deg": list(jc.limits_deg),
                "unit_from": self.unit_source.get(jc.name, "default"),
                "motor_temperature_c": temp.to_json() if temp else None,
            })
        c = self.conn
        return {
            "seq": self.seq,
            "t": now,
            "stale": stale,
            "read_only": True,
            "connection": {
                "state": c.state, "endpoint": c.endpoint, "connected_since": c.connected_since,
                "alive_age_s": round(now - c.last_alive, 3) if c.last_alive else None,
                "last_error": c.last_error, "last_error_kind": c.last_error_kind,
                "attempts": c.attempts, "sessions": c.sessions, "next_retry_in_s": c.next_retry_in_s,
                "namespaces": c.namespaces,
            },
            "device": self.device,
            "profile": {"id": self.profile.id, "name": self.profile.name, "verified": self.profile.verified},
            "joints": joints,
        }
