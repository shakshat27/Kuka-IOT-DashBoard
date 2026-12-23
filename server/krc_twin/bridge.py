"""The OPC UA side: supervised, read-only sessions to the controller and to external sensors.

Design points (each of these was a real flaw in the 2025 prototype, or a trap found since):

* One session per server for the life of the process, not one per HTTP request. Controllers have
  few session slots and opening one every two seconds per browser tab exhausts them.
* Values arrive through a subscription (monitored items), not polling.
* Every value keeps its OPC UA StatusCode and timestamps. A Bad value is shown as Bad, never
  silently turned into ``None`` or a number. Every signal has an expected type (number, bool,
  string, datetime); a value of the wrong type is flagged, not coerced.
* Robot values only change on motion, so "no new value for 3 s" means "robot is still", not "data
  is stale". Liveness needs two things instead: the server answers a heartbeat read, and the
  subscription still publishes (at least its keep-alives). A read alone would not notice a dead
  subscription, which looks exactly like a robot standing still.
* Values from an earlier session are not Good in a new one until the controller sends them again.
* On any failure the session is torn down and rebuilt with exponential backoff and jitter, and
  namespaces and discovered signals are resolved again (a reboot may renumber them).
* Signals are required (joint positions) or optional (everything from the OPC 40010 condition
  model, which is optional in the spec). An optional signal the controller does not offer is
  reported as "not offered", not as an error.
* Optional signals are found by their standard BrowseName relative to the observed nodes, never
  by guessed node ids.
* Read-only: this module only connects, reads, browses and subscribes. There is no code path that
  writes a value or calls a method, and ``readonly.ReadOnlyClient`` refuses to send such a request.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from asyncua import Client, Node, ua

from .config import ExternalSource, Settings
from .nodemap import NodeMapError, ResolvedNodeMap, build_node_map, expand, joint_names
from .profile import RobotProfile, load_profile
from .readonly import ReadOnlyClient

log = logging.getLogger(__name__)

SERVER_CURRENT_TIME = ua.NodeId(ua.ObjectIds.Server_ServerStatus_CurrentTime)

SERVER_STATE = ua.NodeId(ua.ObjectIds.Server_ServerStatus_State)
# server states in which its values must not be taken for live data
_DEAD_STATES = {ua.ServerState.Failed, ua.ServerState.NoConfiguration, ua.ServerState.Suspended,
                ua.ServerState.Shutdown, ua.ServerState.CommunicationFault}


def _unece(code: str) -> int:
    """UNECE Recommendation 20 common code -> OPC UA EUInformation.UnitId (Part 8)."""
    return int.from_bytes(code.encode("ascii"), "big")


_UNIT_IDS = {_unece("DD"): "deg", _unece("C81"): "rad", _unece("E96"): "deg/s", _unece("2A"): "rad/s",
             _unece("M45"): "deg/s2", _unece("2B"): "rad/s2",
             _unece("CEL"): "degC", _unece("KEL"): "K", _unece("FAH"): "degF"}
_UNIT_TEXT = {"°": "deg", "deg": "deg", "degree": "deg", "degrees": "deg", "rad": "rad", "radian": "rad",
              "°/s": "deg/s", "deg/s": "deg/s", "rad/s": "rad/s",
              "°/s²": "deg/s2", "deg/s²": "deg/s2", "deg/s2": "deg/s2", "rad/s²": "rad/s2", "rad/s2": "rad/s2",
              "°c": "degC", "degc": "degC", "k": "K", "°f": "degF"}
_TO_UNIT = {("rad", "deg"): math.degrees, ("rad/s", "deg/s"): math.degrees, ("rad/s2", "deg/s2"): math.degrees,
            ("K", "degC"): lambda v: v - 273.15, ("degF", "degC"): lambda v: (v - 32) / 1.8}
_CONVERTIBLE = {to for _, to in _TO_UNIT}


class UnitProblem(ValueError):
    """The server states a unit this bridge cannot convert; the message is the value's status."""


@dataclass(frozen=True)
class Sig:
    key: str
    node_id: str
    type: str = "number"
    unit: str | None = None
    required: bool = False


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


NOT_OFFERED = "NotOffered"


@dataclass
class ConnectionInfo:
    state: str = "idle"                 # idle | connecting | connected | backoff | stopped
    endpoint: str = ""
    connected_since: float | None = None
    last_alive: float | None = None     # time.monotonic(): a wall-clock step must not fake liveness
    clock_offset_s: float | None = None # controller clock minus this PC's clock
    server_state: str | None = None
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


def _text(v: Any) -> Any:
    if isinstance(v, ua.LocalizedText):
        return v.Text
    if isinstance(v, ua.QualifiedName):
        return v.Name
    return v


def coerce(kind: str, raw: Any) -> tuple[Any, str | None]:
    """Return (value, problem). ``problem`` is None when ``raw`` matches the expected type."""
    v = _text(raw)
    if v is None:
        return None, "NullValue"
    if kind == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None, f"UnexpectedType:{type(raw).__name__}"
        if isinstance(v, float) and not math.isfinite(v):
            return None, "NotFinite"
        return v, None
    if kind == "bool":
        return (v, None) if isinstance(v, bool) else (None, f"UnexpectedType:{type(raw).__name__}")
    if kind == "string":
        return (v, None) if isinstance(v, str) else (str(v), None)
    if kind == "datetime":
        return (v.timestamp(), None) if isinstance(v, datetime) else (None, f"UnexpectedType:{type(raw).__name__}")
    return None, f"UnknownKind:{kind}"


def _plain(v: Any) -> Any:
    v = _text(v)
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, (int, float, str, bool)) or v is None:
        return v
    if isinstance(v, datetime):
        return v.timestamp()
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
    "auth": "authentication rejected: check the username / password environment variables",
    "unreachable": "server unreachable: check network, endpoint address and that the OPC UA server is running",
    "timeout": "server did not answer in time",
    "nodemap": "node map does not match this server: run `krc-twin probe` and fix the profile",
}


class _Handler:
    def __init__(self, link: "OpcuaLink") -> None:
        self.link = link

    def datachange_notification(self, node: Any, val: Any, data: Any) -> None:
        self.link.on_value(node.nodeid.to_string(), data.monitored_item.Value)

    def status_change_notification(self, status: Any) -> None:
        code = getattr(status, "Status", None)
        if code is not None and not ua.StatusCode(code.value if hasattr(code, "value") else code).is_good():
            log.warning("[%s] subscription status change: %s", self.link.name, code)
            self.link.lost.set()


@dataclass
class LinkOptions:
    endpoint: str
    username: str | None = None
    password: str | None = None
    security: str = "None"
    connect_timeout_s: float = 5.0
    session_timeout_s: float = 30.0
    sampling_interval_ms: float = 50
    publishing_interval_ms: float = 100
    heartbeat_interval_s: float = 1.0
    stale_after_s: float = 3.0
    reconnect_min_s: float = 0.5
    reconnect_max_s: float = 30.0
    credential_env: str = "the username / password environment variables"


Plan = Callable[[Client], Awaitable[list[Sig]]]
AWAITING = "AwaitingData"   # nothing received in this session yet; the value is from an earlier one
Convert = Callable[[Sig, Any], Any]


class OpcuaLink:
    """One supervised, read-only OPC UA session: connect -> plan -> subscribe -> heartbeat, forever.

    ``extend`` may find more (optional) signals. It runs after the planned ones are live, because
    browsing a controller can take long and must not hold back the joint positions.
    """

    def __init__(self, name: str, opts: LinkOptions, plan: Plan, convert: Convert | None = None,
                 extend: Plan | None = None) -> None:
        self.name = name
        self.opts = opts
        self.plan = plan
        self.convert = convert
        self.extend = extend
        self.conn = ConnectionInfo(endpoint=opts.endpoint)
        self.values: dict[str, SignalValue] = {}
        self.signals: dict[str, Sig] = {}
        self._by_node: dict[str, Sig] = {}
        self.lost = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._client: Client | None = None
        self._sub: Any = None
        self._sub_since = 0.0

    # ---------------- lifecycle ----------------

    async def start(self) -> None:
        if self._task is None:
            self._stop.clear()
            self._task = asyncio.create_task(self._supervise(), name=f"opcua-{self.name}")

    async def stop(self) -> None:
        self._stop.set()
        self.lost.set()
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
        o = self.opts
        delay = o.reconnect_min_s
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
                hint = _HINTS.get(kind, "error").replace("the username / password environment variables", o.credential_env)
                self.conn.last_error = f"{hint}: {type(exc).__name__}: {exc}"
                log.warning("[%s] session ended: %s", self.name, self.conn.last_error)
                if kind == "auth":   # hammering a rejected login can lock the controller account
                    delay = o.reconnect_max_s
            finally:
                await self._teardown()
                self.conn.connected_since = None
            if self._stop.is_set():
                break
            if self.conn.last_error_kind != "auth" and time.monotonic() - started > 10:   # a session that held for a while resets the backoff
                delay = o.reconnect_min_s
            wait = delay * (0.8 + 0.4 * random.random())
            self.conn.state = "backoff"
            self.conn.next_retry_in_s = round(wait, 2)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
            delay = min(delay * 2, o.reconnect_max_s)

    async def _teardown(self) -> None:
        client, self._client = self._client, None
        self._sub = None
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

    def _make_client(self) -> Client:
        o = self.opts
        client = ReadOnlyClient(o.endpoint, timeout=o.connect_timeout_s)
        client.session_timeout = int(o.session_timeout_s * 1000)
        client.name = "krc-twin (read-only)"
        if o.username:
            client.set_user(o.username)
        if o.password:
            client.set_password(o.password)
        return client

    async def _session(self) -> None:
        o = self.opts
        self.lost.clear()
        client = self._make_client()
        self._client = client
        if o.security and o.security != "None":
            await client.set_security_string(o.security)
        await asyncio.wait_for(client.connect(), timeout=o.connect_timeout_s * 2)

        sigs = await self.plan(client)
        # Whatever an earlier session delivered is history now, and must not pass for this session's data.
        for v in self.values.values():
            if v.good:
                v.good, v.status = False, AWAITING
        self.signals, self._by_node = {}, {}

        sub = await client.create_subscription(
            ua.CreateSubscriptionParameters(
                RequestedPublishingInterval=o.publishing_interval_ms,
                RequestedLifetimeCount=max(30, int(o.stale_after_s * 1000 / o.publishing_interval_ms) * 3),
                RequestedMaxKeepAliveCount=max(3, int(o.heartbeat_interval_s * 1000 / o.publishing_interval_ms)),
                MaxNotificationsPerPublish=0, PublishingEnabled=True, Priority=0),
            _Handler(self))
        failed = await self._subscribe(client, sub, sigs)
        required = [s for s in sigs if s.required]
        failed_required = sum(s.required for s in failed)
        if required and failed_required == len(required):
            raise NodeMapError("no required monitored item could be created; node ids do not exist on this server")

        self._sub, self._sub_since = sub, time.monotonic()
        self.conn.state = "connected"
        self.conn.sessions += 1
        self.conn.connected_since = time.time()
        self.conn.last_alive = time.monotonic()
        self.conn.server_state = self.conn.clock_offset_s = None
        if failed_required:
            self.conn.last_error, self.conn.last_error_kind = f"{failed_required} required signal(s) could not be subscribed", "nodemap"
        else:
            self.conn.last_error = self.conn.last_error_kind = None
        log.info("[%s] connected to %s: %d signals (%d failed)", self.name, o.endpoint, len(sigs), len(failed))

        extending = asyncio.create_task(self._extend(client, sub), name=f"discover-{self.name}") if self.extend else None
        try:
            await self._heartbeat(client)
        finally:
            if extending:
                extending.cancel()
                await asyncio.gather(extending, return_exceptions=True)

    async def _subscribe(self, client: Client, sub: Any, sigs: list[Sig]) -> list[Sig]:
        """Add monitored items; returns the signals the server refused."""
        self.signals.update((s.key, s) for s in sigs)
        self._by_node.update((s.node_id, s) for s in sigs)
        if not sigs:
            return []
        results = await sub.subscribe_data_change([client.get_node(s.node_id) for s in sigs],
                                                  sampling_interval=self.opts.sampling_interval_ms)
        failed = []
        for s, res in zip(sigs, results):
            if isinstance(res, ua.StatusCode):
                self.values[s.key] = SignalValue(good=False, status=f"SubscribeFailed:{res.name}",
                                                 received_at=time.time())
                failed.append(s)
        return failed

    async def _extend(self, client: Client, sub: Any) -> None:
        try:
            await self._subscribe(client, sub, await self.extend(client))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # optional signals: never lose the session over them
            log.warning("[%s] optional signals could not be subscribed: %s", self.name, exc)

    async def _heartbeat(self, client: Client) -> None:
        o = self.opts
        clock, state = client.get_node(SERVER_CURRENT_TIME), client.get_node(SERVER_STATE)
        while not self._stop.is_set():
            # a slow answer is not a dead link: allow the connect timeout before giving up
            timeout = max(o.heartbeat_interval_s * 2, o.connect_timeout_s)
            before = time.time()
            dv = await asyncio.wait_for(clock.read_data_value(raise_on_bad_status=False), timeout=timeout)
            after = time.time()
            st = await asyncio.wait_for(state.read_data_value(raise_on_bad_status=False), timeout=timeout)
            self.conn.last_alive = time.monotonic()
            server_time = _ts(dv.Value.Value) if dv.Value is not None else None
            self.conn.clock_offset_s = round(server_time - (before + after) / 2, 1) if server_time else None
            raw = st.Value.Value if st.Value is not None else None
            try:
                self.conn.server_state = ua.ServerState(raw).name if raw is not None else None
            except ValueError:
                self.conn.server_state = str(raw)
            try:
                await asyncio.wait_for(self.lost.wait(), timeout=o.heartbeat_interval_s)
            except asyncio.TimeoutError:
                pass
            if self.lost.is_set():
                raise ConnectionError("subscription reported connection loss")
            silence, limit = self._publish_silence()
            if silence > 2 * limit:
                raise ConnectionError(f"subscription silent for {silence:.0f} s although the server answers reads")

    def _publish_silence(self) -> tuple[float, float]:
        """(seconds since the subscription last published anything, how long that may be)."""
        if self._sub is None:
            return 0.0, math.inf
        p = self._sub.parameters
        keepalive = (p.RequestedPublishingInterval or 0) / 1000 * (p.RequestedMaxKeepAliveCount or 1)
        last = max(self._sub.last_publish_at or 0.0, self._sub_since)
        return time.monotonic() - last, max(self.opts.stale_after_s, 3 * keepalive)

    # ---------------- data path ----------------

    def on_value(self, node_id: str, dv: ua.DataValue) -> None:
        sig = self._by_node.get(node_id)
        if sig is None:
            return
        now = time.time()
        code = dv.StatusCode if dv.StatusCode is not None else ua.StatusCode()
        raw = dv.Value.Value if dv.Value is not None else None
        val, problem = coerce(sig.type, raw)
        if problem is None and self.convert:
            try:
                val = self.convert(sig, val)
            except UnitProblem as exc:
                problem = str(exc)
        if problem is not None:
            good, status, val = False, (code.name if not code.is_good() else problem), None
        else:
            good, status = code.is_good(), code.name
        self.values[sig.key] = SignalValue(value=val, good=good, status=status,
                                           source_ts=_ts(dv.SourceTimestamp), server_ts=_ts(dv.ServerTimestamp),
                                           received_at=now)
        self.conn.last_alive = time.monotonic()

    @property
    def stale(self) -> bool:
        if self.conn.state != "connected" or self.conn.last_alive is None:
            return True
        if self.conn.server_state in {s.name for s in _DEAD_STATES}:
            return True
        silence, limit = self._publish_silence()
        return time.monotonic() - self.conn.last_alive > self.opts.stale_after_s or silence > limit

    def conn_json(self) -> dict[str, Any]:
        c = self.conn
        return {"state": c.state, "endpoint": c.endpoint, "connected_since": c.connected_since,
                "alive_age_s": round(time.monotonic() - c.last_alive, 3) if c.last_alive else None,
                "clock_offset_s": c.clock_offset_s, "server_state": c.server_state,
                "last_error": c.last_error, "last_error_kind": c.last_error_kind,
                "attempts": c.attempts, "sessions": c.sessions, "next_retry_in_s": c.next_retry_in_s,
                "namespaces": c.namespaces}


# ---------------- discovery helpers (browse only) ----------------

async def _children(client: Client, node: Node) -> list[tuple[str, Node, bool]]:
    """(BrowseName, node, is a Variable) per child: one browse request, however many children."""
    return [(d.BrowseName.Name, client.get_node(ua.NodeId(d.NodeId.Identifier, d.NodeId.NamespaceIndex)),
             d.NodeClass == ua.NodeClass.Variable)
            for d in await node.get_children_descriptions()]


async def _variables_by_name(client: Client, node: Node) -> dict[str, Node]:
    out: dict[str, Node] = {}
    for name, child, is_var in await _children(client, node):
        if is_var:
            out.setdefault(name, child)
    return out


async def _search(client: Client, root: Node, names: set[str], depth: int,
                  max_nodes: int = 3000) -> tuple[dict[str, list[Node]], bool]:
    """Breadth-first search below ``root`` for Variables with the given BrowseNames.

    The second result is False when the search could not see everything (size limit, browse error):
    "not found" is then not the same as "not offered".
    """
    found: dict[str, list[Node]] = {n: [] for n in names}
    frontier, seen, complete = [root], {root.nodeid.to_string()}, True
    for _ in range(depth):
        nxt: list[Node] = []
        for node in frontier:
            try:
                kids = await _children(client, node)
            except (ConnectionError, asyncio.TimeoutError):
                raise
            except Exception:
                complete = False
                continue
            for name, k, is_var in kids:
                key = k.nodeid.to_string()
                if key in seen:
                    continue
                seen.add(key)
                if len(seen) > max_nodes:
                    return found, False
                if not is_var:
                    nxt.append(k)
                elif name in found:
                    found[name].append(k)
        frontier = nxt
    return found, complete


def _resolve_ns(namespaces: dict, server_namespaces: list[str]) -> dict[str, int]:
    out = {}
    for name, ref in namespaces.items():
        if ref.uri and ref.uri in server_namespaces:
            out[name] = server_namespaces.index(ref.uri)
        elif ref.fallback_index < len(server_namespaces):
            out[name] = ref.fallback_index
        else:
            raise NodeMapError(f"namespace {name!r} not found on server")
    return out


class KrcBridge:
    """The controller link (joints, device info, OPC 40010 condition data) plus external sensor links."""

    def __init__(self, settings: Settings, profile: RobotProfile | None = None) -> None:
        self.settings = settings
        self.profile = profile or load_profile(settings.robot_profile)
        self.joints = joint_names(settings.joints.count)
        if [j.name for j in self.profile.joints] != self.joints:
            raise ValueError(f"profile {self.profile.id} joints {[j.name for j in self.profile.joints]} "
                             f"do not match controller joints {self.joints}")
        c = settings.controller
        self.link = OpcuaLink("controller", LinkOptions(
            endpoint=c.endpoint, username=c.username, password=c.password, security=c.security,
            connect_timeout_s=c.connect_timeout_s, session_timeout_s=c.session_timeout_s,
            sampling_interval_ms=c.sampling_interval_ms, publishing_interval_ms=c.publishing_interval_ms,
            heartbeat_interval_s=c.heartbeat_interval_s, stale_after_s=c.stale_after_s,
            reconnect_min_s=c.reconnect_min_s, reconnect_max_s=c.reconnect_max_s,
            credential_env=f"the {c.username_env} / {c.password_env} environment variables"),
            plan=self._plan, convert=self._convert, extend=self._extend)
        self.externals: list[tuple[ExternalSource, OpcuaLink]] = []
        for src in settings.external_sources:
            self.add_external(src)
        self.device: dict[str, Any] = {}
        self.units: dict[str, str] = {}
        self.unit_source: dict[str, str] = {}
        self.eu: dict[str, str] = {}          # signal key -> unit the server states (other than positions)
        self.discovery: dict[str, str] = {}
        self.node_map: ResolvedNodeMap | None = None
        self.seq = 0
        for name in self.joints:
            self.values[f"joint.{name}.position"] = SignalValue()
            if settings.joints.motor_temperature:
                self.values[f"joint.{name}.motor_temperature"] = SignalValue()

    def add_external(self, src: ExternalSource) -> OpcuaLink:
        async def plan(client: Client, src: ExternalSource = src) -> list[Sig]:
            ns = _resolve_ns(src.namespaces, await client.get_namespace_array())
            sigs = []
            for key, s in src.signals.items():
                node = expand(s.node, ns)
                sigs.append(Sig(f"{src.name}.{key}", node, s.type, s.unit, required=False))
            return sigs

        link = OpcuaLink(src.name, LinkOptions(
            endpoint=src.endpoint, username=src.username, password=src.password,
            connect_timeout_s=src.connect_timeout_s, heartbeat_interval_s=src.heartbeat_interval_s,
            stale_after_s=src.stale_after_s, publishing_interval_ms=src.publishing_interval_ms,
            sampling_interval_ms=src.publishing_interval_ms), plan=plan)
        self.externals.append((src, link))
        return link

    # convenience views used throughout (and by tests)
    @property
    def values(self) -> dict[str, SignalValue]:
        return self.link.values

    @property
    def conn(self) -> ConnectionInfo:
        return self.link.conn

    @property
    def stale(self) -> bool:
        return self.link.stale

    def _on_value(self, node_id: str, dv: ua.DataValue) -> None:
        self.link.on_value(node_id, dv)

    async def start(self) -> None:
        await self.link.start()
        for _, link in self.externals:
            await link.start()

    async def stop(self) -> None:
        for _, link in self.externals:
            await link.stop()
        await self.link.stop()

    def _convert(self, sig: Sig, val: Any) -> Any:
        parts = sig.key.split(".")
        have = self.units.get(parts[1]) if parts[0] == "joint" and parts[-1] == "position" else self.eu.get(sig.key)
        if have is None or have == sig.unit or sig.unit not in _CONVERTIBLE:
            return val
        fn = _TO_UNIT.get((have, sig.unit))
        if fn is None:   # e.g. a position in revolutions: showing it as degrees would be a lie
            raise UnitProblem(f"UnexpectedUnit:{have}")
        return fn(val)

    # ---------------- planning a controller session ----------------

    async def _plan(self, client: Client) -> list[Sig]:
        ns_array = await client.get_namespace_array()
        nm = build_node_map(self.settings, ns_array)
        self.node_map = nm
        self.link.conn.namespaces = {
            name: {"index": nm.namespace_indices[name], "resolved_by": nm.resolution[name],
                   "uri": ns_array[nm.namespace_indices[name]]}
            for name in nm.namespace_indices
        }
        await self._read_static(client, nm)
        await self._read_units(client, nm)
        sigs = [Sig(s.key, s.node_id, "number", "deg" if s.quantity == "position" else "degC",
                    required=s.quantity == "position") for s in nm.subscribed]
        await self._read_eu(client, [s for s in sigs if not s.required])
        return sigs

    async def _extend(self, client: Client) -> list[Sig]:
        assert self.node_map is not None
        try:
            sigs = await asyncio.wait_for(self._discover(client, self.node_map), timeout=60)
            await self._read_eu(client, sigs)
            return sigs
        except Exception as exc:  # discovery is best-effort: never lose the required signals over it
            log.warning("condition discovery failed: %s", exc)
            self.discovery = {**self.discovery, "_error": f"{type(exc).__name__}: {exc}"}
            for v in self.values.values():
                if v.status in (AWAITING, NOT_OFFERED):
                    v.status = "DiscoveryFailed"
            return []

    async def _read_eu(self, client: Client, sigs: list[Sig]) -> None:
        for s in sigs:
            self.eu.pop(s.key, None)
            if s.unit in _CONVERTIBLE and (u := await self._server_unit(client, s.node_id)):
                self.eu[s.key] = u

    async def _discover(self, client: Client, nm: ResolvedNodeMap) -> list[Sig]:
        cond = self.settings.condition
        sigs: list[Sig] = []
        disc: dict[str, str] = {}

        def offer(key: str, node: Node | None, spec, note: str = "") -> None:  # noqa: ANN001
            if node is None:
                disc[key] = note or "not offered"
                self.values[key] = SignalValue(status=NOT_OFFERED)
            else:
                disc[key] = node.nodeid.to_string()
                sigs.append(Sig(key, node.nodeid.to_string(), spec.type, spec.unit))

        async def siblings(anchor_id: str) -> tuple[dict[str, Node], str]:
            try:
                parent = await client.get_node(anchor_id).get_parent()
                return (await _variables_by_name(client, parent) if parent is not None else {}), ""
            except (ConnectionError, asyncio.TimeoutError):
                raise
            except Exception as exc:
                return {}, f"not found (browse failed: {type(exc).__name__})"

        for name in self.joints:
            if cond.axis:
                sib, note = await siblings(nm.signals[f"joint.{name}.position"].node_id)
                for key, spec in cond.axis.items():
                    offer(f"joint.{name}.{key}", sib.get(spec.browse_name), spec, note)
            temp = nm.signals.get(f"joint.{name}.motor_temperature")
            if cond.motor and temp:
                sib, note = await siblings(temp.node_id)
                for key, spec in cond.motor.items():
                    offer(f"joint.{name}.{key}", sib.get(spec.browse_name), spec, note)

        if cond.motion_device:
            robot_ps: dict[str, Node] = {}
            try:  # ActualPosition -> ParameterSet -> axis -> Axes -> motion device
                node = client.get_node(nm.signals[f"joint.{self.joints[0]}.position"].node_id)
                for _ in range(4):
                    node = await node.get_parent()
                    if node is None:
                        break
                if node is not None:
                    ps = next((n for bn, n, _ in await _children(client, node) if bn == "ParameterSet"), None)
                    robot_ps = await _variables_by_name(client, ps) if ps is not None else {}
            except Exception as exc:
                log.info("motion device ParameterSet not found: %s", exc)
            for key, spec in cond.motion_device.items():
                offer(f"robot.{key}", robot_ps.get(spec.browse_name), spec)

        if cond.controller:
            found: dict[str, list[Node]] = {}
            complete = True
            if nm.components_folder:
                found, complete = await _search(client, client.get_node(nm.components_folder),
                                      {s.browse_name for s in cond.controller.values()}, cond.search_depth)
            for key, spec in cond.controller.items():
                hits = found.get(spec.browse_name, [])
                if len(hits) == 1:
                    offer(f"controller.{key}", hits[0], spec)
                else:
                    offer(f"controller.{key}", None, spec,
                          ("not offered" if complete else "not found (search incomplete)") if not hits else f"ambiguous: {len(hits)} nodes named {spec.browse_name}")
        self.discovery = disc
        return sigs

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
            u = await self._server_unit(client, spec.node_id)
            self.units[name], self.unit_source[name] = (u, "server") if u else (default, "default")

    async def _server_unit(self, client: Client, node_id: str) -> str | None:
        """Unit from the node's EngineeringUnits; the raw name if we don't know it, None if none is given."""
        try:
            for prop in await client.get_node(node_id).get_properties():
                if (await prop.read_browse_name()).Name == "EngineeringUnits":
                    eu = await prop.read_value()
                    text = (getattr(getattr(eu, "DisplayName", None), "Text", "") or "").strip()
                    return _UNIT_IDS.get(getattr(eu, "UnitId", None)) or _UNIT_TEXT.get(text.lower()) or text or None
        except (ConnectionError, asyncio.TimeoutError):
            raise   # "could not ask" must not become "assume degrees"
        except Exception as exc:
            log.debug("no EngineeringUnits for %s: %s", node_id, exc)
        return None

    # ---------------- views ----------------

    def positions_deg(self) -> list[float | None]:
        out = []
        for name in self.joints:
            v = self.values[f"joint.{name}.position"]
            out.append(v.value if v.good else None)
        return out

    def _sig_json(self, values: dict[str, SignalValue], key: str, unit: str | None) -> dict[str, Any]:
        v = values.get(key) or SignalValue()
        return {**v.to_json(), "unit": unit}

    def numeric_sample(self) -> dict[str, float]:
        """All Good numeric values right now, flat (for trend storage and the health engine)."""
        out: dict[str, float] = {}
        if not self.stale:
            for k, v in self.values.items():
                if (v.good and isinstance(v.value, (int, float)) and not isinstance(v.value, bool)
                        and not k.endswith("start_up_time")):   # a timestamp, not a trend
                    out[k] = float(v.value)
        for src, link in self.externals:
            if link.stale:
                continue
            for k, v in link.values.items():
                if v.good and isinstance(v.value, (int, float)) and not isinstance(v.value, bool):
                    out[k] = float(v.value)
        return out

    def snapshot(self) -> dict[str, Any]:
        self.seq += 1
        now = time.time()
        cond = self.settings.condition
        joints = []
        for jc in self.profile.joints:
            pos = self.values[f"joint.{jc.name}.position"]
            temp = self.values.get(f"joint.{jc.name}.motor_temperature")
            deg = pos.value if pos.good else None
            condition = {key: self._sig_json(self.values, f"joint.{jc.name}.{key}", spec.unit)
                         for key, spec in {**cond.axis, **cond.motor}.items()}
            joints.append({
                "name": jc.name,
                "position_deg": pos.to_json(),
                "twin_rad": jc.to_twin_rad(deg) if deg is not None else None,
                "within_limits": jc.within_limits(deg) if deg is not None else None,
                "limits_deg": list(jc.limits_deg),
                "max_speed_dps": jc.max_speed_dps,
                "unit_from": self.unit_source.get(jc.name, "default"),
                "motor_temperature_c": temp.to_json() if temp else None,
                "condition": condition,
            })
        external = {}
        for src, link in self.externals:
            external[src.name] = {
                "simulated": src.simulated, "stale": link.stale, "connection": link.conn_json(),
                "signals": {k: {**self._sig_json(link.values, f"{src.name}.{k}", s.unit), "joint": s.joint}
                            for k, s in src.signals.items()},
            }
        return {
            "seq": self.seq,
            "t": now,
            "stale": self.stale,
            "read_only": True,
            "connection": {**self.link.conn_json(), "discovery": self.discovery},
            "device": self.device,
            "profile": {"id": self.profile.id, "name": self.profile.name, "verified": self.profile.verified},
            "joints": joints,
            "robot": {k: self._sig_json(self.values, f"robot.{k}", s.unit) for k, s in cond.motion_device.items()},
            "controller": {k: self._sig_json(self.values, f"controller.{k}", s.unit) for k, s in cond.controller.items()},
            "external": external,
        }
