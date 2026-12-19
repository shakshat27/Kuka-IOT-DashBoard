"""Turn profile templates into concrete OPC UA node ids for one connected server.

Templates look like ``"{robot};s=5001.Robot.Axes.A{n}.ParameterSet.ActualPosition"``.
``{robot}`` is replaced by ``ns=<index>`` where the index is looked up from the server's
namespace array by URI (when the profile knows it) or taken from the observed fallback index.
Resolution is redone on every (re)connect because a controller reboot may renumber namespaces.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from .config import Settings

log = logging.getLogger(__name__)

_PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class NodeMapError(ValueError):
    pass


@dataclass(frozen=True)
class SignalSpec:
    key: str            # e.g. "joint.A1.position"
    node_id: str        # e.g. "ns=8;s=5001.Robot.Axes.A1.ParameterSet.ActualPosition"
    group: str          # "joint" | "device"
    joint: str | None = None
    quantity: str | None = None


@dataclass
class ResolvedNodeMap:
    namespace_indices: dict[str, int]
    resolution: dict[str, str]          # namespace name -> "uri" | "fallback" | "fallback (uri missing)"
    signals: dict[str, SignalSpec] = field(default_factory=dict)
    components_folder: str | None = None

    @property
    def subscribed(self) -> list[SignalSpec]:
        return [s for s in self.signals.values() if s.group == "joint"]

    @property
    def static(self) -> list[SignalSpec]:
        return [s for s in self.signals.values() if s.group == "device"]


def joint_names(count: int) -> list[str]:
    return [f"A{n}" for n in range(1, count + 1)]


def resolve_namespaces(settings: Settings, server_namespaces: list[str]) -> tuple[dict[str, int], dict[str, str]]:
    indices: dict[str, int] = {}
    how: dict[str, str] = {}
    for name, ref in settings.namespaces.items():
        if ref.uri and ref.uri in server_namespaces:
            indices[name] = server_namespaces.index(ref.uri)
            how[name] = "uri"
        else:
            if ref.uri:
                log.warning("namespace %r uri %r not offered by server; using fallback index %d",
                            name, ref.uri, ref.fallback_index)
                how[name] = "fallback (uri missing)"
            else:
                how[name] = "fallback"
            if ref.fallback_index >= len(server_namespaces):
                raise NodeMapError(
                    f"namespace {name!r}: fallback index {ref.fallback_index} does not exist "
                    f"(server has {len(server_namespaces)} namespaces)")
            indices[name] = ref.fallback_index
    return indices, how


def expand(template: str, indices: dict[str, int], n: int | None = None) -> str:
    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        if name == "n":
            if n is None:
                raise NodeMapError(f"template {template!r} uses {{n}} outside a joint signal")
            return str(n)
        if name not in indices:
            raise NodeMapError(f"template {template!r} references unknown namespace {name!r}")
        return f"ns={indices[name]}"

    out = _PLACEHOLDER.sub(sub, template)
    if not out.startswith("ns=") and not out.startswith(("i=", "s=", "g=", "b=")):
        raise NodeMapError(f"template {template!r} did not expand to a node id: {out!r}")
    return out


def build_node_map(settings: Settings, server_namespaces: list[str]) -> ResolvedNodeMap:
    indices, how = resolve_namespaces(settings, server_namespaces)
    nm = ResolvedNodeMap(namespace_indices=indices, resolution=how)
    j = settings.joints
    for i, name in enumerate(joint_names(j.count), start=1):
        nm.signals[f"joint.{name}.position"] = SignalSpec(
            f"joint.{name}.position", expand(j.position, indices, i), "joint", name, "position")
        if j.motor_temperature:
            nm.signals[f"joint.{name}.motor_temperature"] = SignalSpec(
                f"joint.{name}.motor_temperature", expand(j.motor_temperature, indices, i),
                "joint", name, "motor_temperature")
    d = settings.device
    for attr in ("manufacturer", "model", "user_level"):
        tpl = getattr(d, attr)
        if tpl:
            nm.signals[f"device.{attr}"] = SignalSpec(f"device.{attr}", expand(tpl, indices), "device",
                                                      quantity=attr)
    if d.components_folder:
        nm.components_folder = expand(d.components_folder, indices)
    return nm
