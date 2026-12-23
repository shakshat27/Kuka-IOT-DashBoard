"""Deterministic physics-ish model behind the simulated KRC and the simulated vibration sensor.

It is separate from the OPC UA server so tests can step it through hours of simulated
operation in milliseconds. Everything here is synthetic: plausible shapes, not KR 16 physics.

Healthy behaviour
  * motion: looping pick-and-place cycle (min-jerk moves between waypoints)
  * motor temperature: first-order thermal model, heats with |speed| and load, cools to ambient
  * effective load rate: % of continuous rating, rises with speed (and with friction)
  * vibration features (per monitored gearbox): RMS velocity grows with speed; kurtosis ~3
  * controller: cabinet temperature, two fans, energy counter, power-on time

Wear injection (``Wear``) ramps a friction factor on one axis from 0 to ``severity`` over
``ramp_s``. Friction adds heat and load, raises vibration RMS and makes it impulsive
(higher kurtosis) — the signature of a wearing gearbox. ``fan`` wear slows the cabinet fan.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

WAYPOINTS = [
    (0, -90, 90, 0, 0, 0),
    (35, -60, 100, 0, -40, 20),
    (35, -45, 105, 0, -60, 20),
    (35, -70, 95, 10, -30, 60),
    (-40, -65, 100, -10, -35, -45),
    (-40, -50, 108, -10, -58, -45),
    (-40, -75, 92, 0, -20, 0),
]
SEGMENT_S = 2.5
DWELL_S = 0.4
AMBIENT_C = 30.0
# axes that carry a (simulated) external vibration sensor on their gearbox
VIBRATION_AXES = (1, 2, 3)


def _min_jerk(s: float) -> float:
    s = min(max(s, 0.0), 1.0)
    return 10 * s**3 - 15 * s**4 + 6 * s**5


def pose_at(t: float) -> list[float]:
    n = len(WAYPOINTS)
    period = SEGMENT_S + DWELL_S
    k = int(t // period) % n
    local = t % period
    a, b = WAYPOINTS[k], WAYPOINTS[(k + 1) % n]
    s = _min_jerk(local / SEGMENT_S)
    return [qa + (qb - qa) * s for qa, qb in zip(a, b)]


@dataclass
class Wear:
    kind: str            # "gearbox" | "fan"
    axis: int = 3        # 1-based, for gearbox wear
    start_s: float = 0.0
    ramp_s: float = 600.0
    severity: float = 0.6

    def level(self, t: float) -> float:
        if t <= self.start_s:
            return 0.0
        return self.severity * min(1.0, (t - self.start_s) / max(self.ramp_s, 1e-6))


@dataclass
class SimState:
    t: float = 0.0
    q: list[float] = field(default_factory=lambda: pose_at(0.0))
    speed: list[float] = field(default_factory=lambda: [0.0] * 6)
    accel: list[float] = field(default_factory=lambda: [0.0] * 6)
    temp: list[float] = field(default_factory=lambda: [AMBIENT_C + 2] * 6)
    load_rate: list[float] = field(default_factory=lambda: [0.0] * 6)
    # vibration feature accumulators (per sensor axis)
    vib_rms: dict[int, float] = field(default_factory=dict)
    vib_peak: dict[int, float] = field(default_factory=dict)
    vib_kurtosis: dict[int, float] = field(default_factory=dict)
    cabinet_temp: float = 35.0
    cabinet_fan_rpm: float = 2800.0
    cpu_fan_rpm: float = 3600.0
    energy_kwh: float = 1234.5
    power_on_s: float = 3_600 * 5_000


class SimModel:
    def __init__(self, seed: int = 0, wear: list[Wear] | None = None) -> None:
        self.rng = random.Random(seed)
        self.wear = wear or []
        self.ambient_c = AMBIENT_C      # room temperature; tests change it
        self.motor_tau_s = 100.0        # thermal time constant of the motors (short, to keep the demo quick)
        self.s = SimState()
        self._speed_ewma = [0.0] * 6
        self._vib_ewma: dict[int, list[float]] = {a: [0.0, 0.0, 3.0] for a in VIBRATION_AXES}

    def friction(self, axis: int, t: float) -> float:
        return sum(w.level(t) for w in self.wear if w.kind == "gearbox" and w.axis == axis)

    def fan_wear(self, t: float) -> float:
        return sum(w.level(t) for w in self.wear if w.kind == "fan")

    def step(self, dt: float, frozen: bool = False) -> SimState:
        s = self.s
        t = s.t + dt
        q = s.q if frozen else pose_at(t)
        for i in range(6):
            v = (q[i] - s.q[i]) / dt
            s.accel[i] = (v - s.speed[i]) / dt
            s.speed[i] = v
            sp = abs(v)
            f = self.friction(i + 1, t)
            self._speed_ewma[i] += (sp - self._speed_ewma[i]) * min(1.0, dt / 20.0)
            # thermal: heat ~ speed * (1 + friction), cool towards ambient
            heat = 0.02 * sp * (1.0 + 1.5 * f) + 0.05 * f
            s.temp[i] += dt / self.motor_tau_s * (100.0 * heat - (s.temp[i] - self.ambient_c))
            # effective load: % of continuous rating, smoothed (vendors use a Joule integral)
            target = min(100.0, 8.0 + 1.1 * self._speed_ewma[i] * (1.0 + 1.2 * f))
            s.load_rate[i] += (target - s.load_rate[i]) * min(1.0, dt / 30.0)
        for a in VIBRATION_AXES:
            f = self.friction(a, t)
            sp = abs(s.speed[a - 1])
            rms = (0.6 + 0.035 * sp) * (1.0 + 2.5 * f) + self.rng.gauss(0, 0.04)
            kurt = 3.0 + 6.0 * f + self.rng.gauss(0, 0.15)
            e = self._vib_ewma[a]
            k = min(1.0, dt / 1.0)   # sensors publish ~1 s feature windows
            e[0] += (max(rms, 0.0) - e[0]) * k
            e[2] += (kurt - e[2]) * k
            e[1] = e[0] * (1.6 + 0.4 * f + abs(self.rng.gauss(0, 0.05)))  # peak
            s.vib_rms[a], s.vib_peak[a], s.vib_kurtosis[a] = e[0], e[1], e[2]
        fw = self.fan_wear(t)
        s.cabinet_fan_rpm = 2800.0 * (1.0 - fw) + self.rng.gauss(0, 15)
        s.cpu_fan_rpm = 3600.0 + self.rng.gauss(0, 20)
        avg_speed = sum(abs(v) for v in s.speed) / 6
        target_cab = self.ambient_c + 3.0 + 0.05 * avg_speed + 12.0 * fw
        s.cabinet_temp += (target_cab - s.cabinet_temp) * min(1.0, dt / 120.0)
        s.energy_kwh += dt / 3600.0 * (0.4 + 0.004 * avg_speed)
        s.power_on_s += dt
        s.q = list(q)
        s.t = t
        return s


def duration_string(seconds: float) -> str:
    """ISO 8601 duration, our best guess at 40010's 'DurationString' (format not fixed by the spec)."""
    total = int(seconds)
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    return f"P{d}DT{h}H{m}M{sec}S"


def finite(x: float) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x)
