"""Condition monitoring with early warning (not remaining-useful-life prediction).

Every ``window_s`` the engine turns raw samples into features per axis and for the controller,
compares each feature with what a *healthy* robot did under the *same operating conditions*,
and raises WATCH / ALARM when the difference stays large for several windows.

Why "same operating conditions": a motor runs hotter on a fast cycle than on a slow one, and a
gearbox vibrates more at speed. Comparing raw values against fixed thresholds either misses
wear or cries wolf every time the program changes. So each feature y is modelled against an
operating-load regressor x learned during a baseline period:

    y ≈ a + b·x          (least squares over baseline windows, b ≥ 0)
    score = direction · (y − (a + b·x)) / σ      σ = spread of the baseline residuals

  feature                  x (regressor)                          direction
  motor temperature        speed, exponentially averaged with     +1 (hotter is bad)
                           the motor's thermal time constant
  effective load rate      speed, averaged over ~1 window         +1
  vibration RMS            speed in the same window               +1
  vibration kurtosis       none (constant)                        +1
  cabinet fan speed        none (constant)                        −1 (slower is bad)
  cabinet temperature      none                                   +1

Where the comparison would not be sound, no judgement is made, and the state says why:

  * Outside the range of x seen in the baseline (another program, a much faster cycle) the line is
    a guess. The feature is "not_comparable" and keeps its level. If the baseline itself covered
    hardly any range (one steady cycle), the slope is noise, so none is used.
  * Room temperature moves every motor and the cabinet together. The median deviation of the *other*
    motors is subtracted from each temperature. The price: a fault that heats all axes equally shows
    up only at the hard limits.
  * A motor's temperature depends on the last few thermal time constants. After a start or a gap that
    history is unknown, so temperature is neither learned nor judged until it is ("warming_up").
  * A feature needs samples for at least half of the window ("no_data" otherwise).

Hard limits (motor temperature, load rate, cabinet temperature) alarm regardless of baseline.

There is deliberately no remaining-useful-life number: that needs run-to-failure data, which
this system does not have. What it can say honestly is "this axis now behaves measurably
differently from how it behaved when healthy, here is by how much, and since when".
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .config import HealthConfig

LEVELS = ("ok", "watch", "alarm")
IDLE_DPS = 0.1   # a window in which no axis averaged more than this counts as "not moving"


@dataclass
class FeatureModel:
    name: str
    scope: str
    direction: int = 1
    regressed: bool = True
    min_sigma: float = 0.3
    xs: list[float] = field(default_factory=list)
    ys: list[float] = field(default_factory=list)
    a: float | None = None
    b: float = 0.0
    sigma: float | None = None
    sigma_raw: float | None = None      # spread without the common-mode correction
    x_lo: float = 0.0                   # range of x the baseline covers
    x_hi: float = 0.0
    ws: list[int] = field(default_factory=list)   # window number of each baseline sample
    state: str = "no_data"              # ok | learning | warming_up | not_comparable | no_data | no_baseline
    watch_run: int = 0
    alarm_run: int = 0
    clear_run: int = 0
    level: str = "ok"
    last_score: float | None = None
    last_value: float | None = None
    last_expected: float | None = None

    @property
    def learned(self) -> bool:
        return self.a is not None

    def fit(self, min_n: int = 3) -> None:
        xs, ys = self.xs, self.ys
        n = len(ys)
        if n < min_n:
            return
        mx, span = sum(xs) / n, max(xs) - min(xs)
        self.b = 0.0
        if self.regressed and span > 0.2 * mx:   # otherwise a slope would be fitted to noise
            my = sum(ys) / n
            sxx = sum((x - mx) ** 2 for x in xs)
            self.b = max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx)
        self.a = statistics.median(y - self.b * x for x, y in zip(xs, ys))
        margin = max(0.05 * max(xs), 0.25 * span)
        self.x_lo, self.x_hi = min(xs) - margin, max(xs) + margin
        self.sigma = self.sigma_raw = _spread(self.residuals(), self.min_sigma)

    def residuals(self) -> list[float]:
        return [y - self.predict(x) for x, y in zip(self.xs, self.ys)]

    def predict(self, x: float) -> float:
        return (self.a or 0.0) + self.b * (x if self.regressed else 0.0)

    def in_range(self, x: float) -> bool:
        return not self.regressed or self.x_lo <= x <= self.x_hi

    _SAVED = ("a", "b", "sigma", "sigma_raw", "x_lo", "x_hi", "level")

    def to_state(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self._SAVED}

    def load_state(self, st: dict[str, Any]) -> None:
        for k in self._SAVED:
            setattr(self, k, st[k])


def _spread(res: list[float], floor: float) -> float:
    """Robust sigma that still covers what the healthy robot regularly did.

    MAD alone ignores up to half of the windows: a healthy cool-down in every break would look like
    an outlier and alarm at every later break. The 95th percentile keeps such windows in.
    """
    med = statistics.median(res)
    dev = sorted(abs(r - med) for r in res)
    return max(1.4826 * statistics.median(dev), dev[min(len(dev) - 1, int(0.95 * len(dev)))] / 1.96, floor)


class _History:
    """Exponential average of speed that knows how much of its past it has actually seen."""

    def __init__(self, tau_s: float) -> None:
        self.tau_s, self.num, self.weight = tau_s, 0.0, 0.0

    def update(self, x: float | None, dt: float) -> None:
        k = 1 - math.exp(-dt / self.tau_s)
        self.num *= 1 - k
        self.weight *= 1 - k
        if x is not None:
            self.num += k * x
            self.weight += k

    @property
    def value(self) -> float | None:
        return self.num / self.weight if self.weight >= 0.9 else None


@dataclass
class Event:
    t: float
    level: str
    scope: str
    feature: str | None
    message: str
    data: dict[str, Any]


class _Window:
    def __init__(self, start: float) -> None:
        self.start = start
        self.n = 0
        self.vals: dict[str, list[float]] = {}

    def add(self, k: str, v: float) -> None:
        self.vals.setdefault(k, []).append(v)

    def mean(self, k: str) -> float | None:
        v = self.vals.get(k)
        return sum(v) / len(v) if v and len(v) >= 0.5 * self.n else None


class HealthEngine:
    def __init__(self, cfg: HealthConfig, joints: list[str], vibration: dict[str, dict[str, str]] | None = None,
                 sample_hz: float | None = None) -> None:
        """``vibration`` maps joint -> {"v_rms": signal_key, "kurtosis": signal_key} for external sensors."""
        self.cfg = cfg
        self.joints = joints
        self.vibration = vibration or {}
        self.sample_hz = sample_hz
        self.models: dict[str, FeatureModel] = {}
        self.window: _Window | None = None
        self.windows_seen = 0
        self.baseline_done = 0
        self.baseline_wait: str | None = "waiting for data"   # why the baseline is not advancing
        self._idle_windows = 0
        self._thermal = {j: _History(cfg.thermal_tau_s) for j in joints}
        self._recent = {j: _History(cfg.window_s) for j in joints}
        self._prev_pos: dict[str, tuple[float, float]] = {}
        self.last_window_t: float | None = None
        self.hard: dict[str, str] = {}   # feature -> message, while a hard limit is exceeded
        for j in joints:
            self._model(f"{j}.motor_temperature", j, min_sigma=0.4)
            self._model(f"{j}.effective_load_rate", j, min_sigma=1.0)
            if j in self.vibration:
                self._model(f"{j}.v_rms", j, min_sigma=0.05)
                self._model(f"{j}.kurtosis", j, regressed=False, min_sigma=0.3)
        self._model("controller.cabinet_fan_speed", "controller", direction=-1, regressed=False, min_sigma=40.0)
        self._model("controller.temperature", "controller", regressed=False, min_sigma=0.5)

    def _model(self, name: str, scope: str, direction: int = 1, regressed: bool = True, min_sigma: float = 0.3) -> None:
        self.models[name] = FeatureModel(name, scope, direction, regressed, min_sigma)

    # ---------------- persistence of the learned baseline ----------------

    def baseline_state(self) -> dict[str, Any]:
        """The learned baseline plus the current levels, so a restart does not clear an alarm."""
        return {"baseline_done": self.baseline_done, "hard": self.hard,
                "models": {k: m.to_state() for k, m in self.models.items() if m.learned}}

    def load_baseline(self, st: dict[str, Any] | None) -> None:
        if not st:
            return
        for k, ms in st.get("models", {}).items():
            if k in self.models:
                self.models[k].load_state(ms)
        self.hard = dict(st.get("hard", {}))
        self.baseline_done = int(st.get("baseline_done", 0))

    @property
    def learning(self) -> bool:
        return self.baseline_done < self.cfg.baseline_windows

    # ---------------- ingest ----------------

    def ingest(self, t: float, sample: dict[str, float]) -> list[Event]:
        if self.window is None or t < self.window.start:   # first sample, or the PC clock was set back
            self.window = _Window(t)
            self._prev_pos.clear()
        events: list[Event] = []
        if t - self.window.start >= self.cfg.window_s:
            events = self._close(self.window, t)
            self.window = _Window(t)
        w = self.window
        # only samples that carry controller data count towards window coverage: while the link
        # is down the sample is empty, and such a window must not be judged or learned from
        if any(k.startswith("joint.") for k in sample):
            w.n += 1
        for j in self.joints:
            sp = sample.get(f"joint.{j}.speed")
            pos = sample.get(f"joint.{j}.position")
            if sp is None and pos is not None:       # no ActualSpeed offered: derive it from position
                prev = self._prev_pos.get(j)
                if prev and 0 < t - prev[0] < 1.0:
                    sp = (pos - prev[1]) / (t - prev[0])
            if pos is not None:
                self._prev_pos[j] = (t, pos)
            if sp is not None:
                w.add(f"{j}.speed_abs", abs(sp))
            for f in ("motor_temperature", "effective_load_rate"):
                v = sample.get(f"joint.{j}.{f}")
                if v is not None:
                    w.add(f"{j}.{f}", v)
            for feat, key in self.vibration.get(j, {}).items():
                v = sample.get(key)
                if v is not None and feat in ("v_rms", "kurtosis"):
                    w.add(f"{j}.{feat}", v)
        for f in ("cabinet_fan_speed", "temperature"):
            v = sample.get(f"controller.{f}")
            if v is not None:
                w.add(f"controller.{f}", v)
        return events

    def _coverage_ok(self, w: _Window, t_end: float) -> bool:
        if w.n == 0:
            return False
        if not self.sample_hz:
            return w.n >= 3
        return w.n >= 0.5 * self.sample_hz * (t_end - w.start)

    def _close(self, w: _Window, t_end: float) -> list[Event]:
        self.windows_seen += 1
        self.last_window_t = t_end
        dt = t_end - w.start
        for m in self.models.values():
            m.state = "no_data"
        if not self._coverage_ok(w, t_end):   # mostly disconnected: no judgement on half a window
            for j in self.joints:
                self._thermal[j].update(None, dt)
                self._recent[j].update(None, dt)
            self.baseline_wait = "not enough controller data"
            return []
        feats: dict[str, tuple[float, float]] = {}   # model -> (y, x)
        speeds = {j: w.mean(f"{j}.speed_abs") for j in self.joints}
        warming = False
        for j, sp in speeds.items():
            self._thermal[j].update(sp, dt)
            self._recent[j].update(sp, dt)
            for feat, x in (("motor_temperature", self._thermal[j].value), ("effective_load_rate", self._recent[j].value),
                            ("v_rms", sp), ("kurtosis", sp)):
                name = f"{j}.{feat}"
                y = w.mean(name)
                if y is None or sp is None:
                    continue
                if x is None:
                    self.models[name].state, warming = "warming_up", True
                else:
                    feats[name] = (y, x)
        for f in ("cabinet_fan_speed", "temperature"):
            y = w.mean(f"controller.{f}")
            if y is not None:
                feats[f"controller.{f}"] = (y, 0.0)

        events = self._hard_limits(t_end, w)
        if self.learning:
            return events + self._learn(t_end, feats, speeds, warming)
        shifts = self._common_shift({n: y - self.models[n].predict(x) for n, (y, x) in feats.items()
                                     if self._is_motor_temp(n) and self.models[n].learned and self.models[n].in_range(x)})
        for name, (y, x) in feats.items():
            m = self.models[name]
            if not m.learned:
                m.state = "no_baseline"
                continue
            if not m.in_range(x):
                m.state = "not_comparable"   # keeps its level: neither worse nor recovered
                continue
            shift = shifts(name)
            exp = m.predict(x) + (shift or 0.0)
            score = m.direction * (y - exp) / ((m.sigma if shift is not None else m.sigma_raw) or 1.0)
            m.state, m.last_score, m.last_value, m.last_expected = "ok", round(score, 2), y, exp
            ev = self._update_level(m, score, t_end)
            if ev:
                events.append(ev)
        return events

    @staticmethod
    def _is_motor_temp(name: str) -> bool:
        return name.endswith(".motor_temperature")

    def _common_shift(self, residuals: dict[str, float]) -> Callable[[str], float | None]:
        """What the room did: for a temperature feature, the median deviation of the other motors.

        None when it does not apply, or when fewer than three other motors can tell.
        """
        def shift(name: str) -> float | None:
            if not (self._is_motor_temp(name) or name == "controller.temperature"):
                return None
            others = [r for n, r in residuals.items() if n != name]
            return statistics.median(others) if len(others) >= 3 else None
        return shift

    def _learn(self, t: float, feats: dict[str, tuple[float, float]], speeds: dict[str, float | None],
               warming: bool) -> list[Event]:
        known = [s for s in speeds.values() if s is not None]
        idle = bool(known) and max(known) < IDLE_DPS
        for name in feats:
            self.models[name].state = "learning"
            self.models[name].last_value = feats[name][0]
        self.baseline_wait = ("nothing measured" if not feats else "building up thermal history" if warming
                              else "robot is not moving" if idle else None)
        if not feats or warming:
            return []
        if idle:   # breaks belong in the baseline, but a parked robot must not complete it
            self._idle_windows += 1
            if self._idle_windows > self.cfg.baseline_windows // 4:
                return []
        for name, (y, x) in feats.items():
            m = self.models[name]
            m.xs.append(x)
            m.ys.append(y)
            m.ws.append(self.windows_seen)
        self.baseline_done += not idle
        if self.learning:
            return []
        for m in self.models.values():
            m.fit(max(3, self.cfg.baseline_windows // 4))
        # the same correction as in monitoring, applied to the baseline, gives the matching spread
        by_window: dict[int, dict[str, float]] = {}
        for n, m in self.models.items():
            if m.learned and self._is_motor_temp(n):
                for win, res in zip(m.ws, m.residuals()):
                    by_window.setdefault(win, {})[n] = res
        shifts = {win: self._common_shift(res) for win, res in by_window.items()}
        for n, m in self.models.items():
            if m.learned:
                corrected = [r - s for win, r in zip(m.ws, m.residuals())
                             if win in shifts and (s := shifts[win](n)) is not None]
                if corrected:
                    m.sigma = _spread(corrected, m.min_sigma)
        for m in self.models.values():
            m.xs, m.ys, m.ws = [], [], []   # baseline kept as parameters only
        return [Event(t, "info", "system", None,
                      f"baseline learned from {self.baseline_done} windows; drift monitoring active",
                      {"models": sum(m.learned for m in self.models.values())})]

    def _update_level(self, m: FeatureModel, score: float, t: float) -> Event | None:
        c = self.cfg
        m.alarm_run = m.alarm_run + 1 if score >= c.alarm_z else 0
        m.watch_run = m.watch_run + 1 if score >= c.watch_z else 0
        m.clear_run = m.clear_run + 1 if score < c.watch_z else 0
        new = m.level
        if m.alarm_run >= c.persist_windows:
            new = "alarm"
        elif m.watch_run >= c.persist_windows and m.level == "ok":
            new = "watch"
        elif m.clear_run >= c.persist_windows:
            new = "ok"
        if new == m.level:
            return None
        old, m.level = m.level, new
        unit = "°C" if "temperature" in m.name else ("%" if "load" in m.name else ("rpm" if "fan" in m.name else ""))
        direction = "above" if m.direction > 0 else "below"
        msg = (f"{m.name}: {m.last_value:.2f}{unit} vs {m.last_expected:.2f}{unit} expected for this load "
               f"({abs(score):.1f}σ {direction} healthy baseline)") if new != "ok" else f"{m.name}: back within baseline"
        return Event(t, new, m.scope, m.name, msg, {"from": old, "score": round(score, 2),
                                                     "value": m.last_value, "expected": m.last_expected})

    def _hard_limits(self, t: float, w: _Window) -> list[Event]:
        """Fixed limits; an event only when a limit is first crossed and when it clears."""
        now: dict[str, tuple[str, str, dict]] = {}
        for ev in self._limit_checks(t, w):
            now[ev.feature] = (ev.scope, ev.message, ev.data)
        out = []
        for feat, (scope, msg, data) in now.items():
            if feat not in self.hard:
                out.append(Event(t, "alarm", scope, feat, msg, data))
        for feat in list(self.hard):
            if feat in now:
                continue
            if w.mean(feat) is None:   # an overheated sensor that stops reporting has not cooled down
                now[feat] = (feat.split(".")[0], self.hard[feat], {})
            else:
                out.append(Event(t, "ok", feat.split(".")[0], feat, f"{feat}: back below hard limit", {}))
        self.hard = {f: m for f, (_, m, _) in now.items()}
        return out

    def _limit_checks(self, t: float, w: _Window) -> list[Event]:
        c = self.cfg
        out = []
        for j in self.joints:
            v = w.mean(f"{j}.motor_temperature")
            if v is not None and v >= c.motor_temp_alarm_c:
                out.append(Event(t, "alarm", j, f"{j}.motor_temperature",
                                 f"{j} motor temperature {v:.1f}°C at or above limit {c.motor_temp_alarm_c}°C", {"value": v}))
            v = w.mean(f"{j}.effective_load_rate")
            if v is not None and v >= c.load_rate_alarm_pct:
                out.append(Event(t, "alarm", j, f"{j}.effective_load_rate",
                                 f"{j} effective load {v:.0f}% at or above {c.load_rate_alarm_pct}% of continuous rating",
                                 {"value": v}))
        v = w.mean("controller.temperature")
        if v is not None and v >= c.cabinet_temp_alarm_c:
            out.append(Event(t, "alarm", "controller", "controller.temperature",
                             f"cabinet temperature {v:.1f}°C at or above {c.cabinet_temp_alarm_c}°C", {"value": v}))
        return out

    # ---------------- view ----------------

    def state(self) -> dict[str, Any]:
        """Per scope: watch / alarm if any feature is at that level; "ok" only if every feature with a
        baseline was judged in the last window, "partial" if some were, else "learning" or "unknown"."""
        scopes: dict[str, dict[str, Any]] = {}
        for m in self.models.values():
            s = scopes.setdefault(m.scope, {"level": "learning" if self.learning else "unknown",
                                              "judged": 0, "judgeable": 0, "features": {}})
            judged = m.state == "ok"
            s["judged"] += judged
            s["judgeable"] += m.learned
            s["features"][m.name.split(".", 1)[1]] = {
                "level": m.level, "state": m.state, "score": m.last_score if judged else None,
                "value": m.last_value, "expected": m.last_expected, "learned": m.learned}
            if m.level != "ok" or (judged and s["level"] not in LEVELS):
                if s["level"] not in LEVELS or LEVELS.index(m.level) > LEVELS.index(s["level"]):
                    s["level"] = m.level
        for s in scopes.values():
            if s["level"] == "ok" and s["judged"] < s["judgeable"]:
                s["level"] = "partial"
        for feat, msg in self.hard.items():
            s = scopes.setdefault(feat.split(".")[0], {"level": "ok", "features": {}})
            s["level"] = "alarm"
            s.setdefault("hard_limits", []).append(msg)
        return {"learning": self.learning, "baseline_done": self.baseline_done,
                "baseline_needed": self.cfg.baseline_windows,
                "baseline_wait": self.baseline_wait if self.learning else None, "window_s": self.cfg.window_s,
                "windows_seen": self.windows_seen, "last_window_t": self.last_window_t,
                "thresholds": {"watch_z": self.cfg.watch_z, "alarm_z": self.cfg.alarm_z,
                               "persist_windows": self.cfg.persist_windows},
                "scopes": scopes}
