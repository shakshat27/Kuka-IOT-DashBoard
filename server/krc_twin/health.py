"""Condition monitoring with early warning (not remaining-useful-life prediction).

Every ``window_s`` the engine turns raw samples into features per axis and for the controller,
compares each feature with what a *healthy* robot did under the *same operating conditions*,
and raises WATCH / ALARM when the difference stays large for several windows.

Why "same operating conditions": a motor runs hotter on a fast cycle than on a slow one, and a
gearbox vibrates more at speed. Comparing raw values against fixed thresholds either misses
wear or cries wolf every time the program changes. So each feature y is modelled against an
operating-load regressor x learned during a baseline period:

    y ≈ a + b·x          (least squares over baseline windows)
    score = direction · (y − (a + b·x)) / σ      σ = robust (MAD) spread of baseline residuals

  feature                  x (regressor)                          direction
  motor temperature        speed, exponentially averaged with     +1 (hotter is bad)
                           the motor's thermal time constant
  effective load rate      speed, averaged over ~1 window         +1
  vibration RMS / kurtosis speed in the same window               +1
  cabinet fan speed        none (constant)                        −1 (slower is bad)
  cabinet temperature      none                                   +1

Hard limits (motor temperature, load rate, cabinet temperature) alarm regardless of baseline.

There is deliberately no remaining-useful-life number: that needs run-to-failure data, which
this system does not have. What it can say honestly is "this axis now behaves measurably
differently from how it behaved when healthy, here is by how much, and since when".
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from typing import Any

from .config import HealthConfig

LEVELS = ("ok", "watch", "alarm")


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

    def fit(self) -> None:
        xs, ys = self.xs, self.ys
        n = len(ys)
        if n < 3:
            return
        if self.regressed and n >= 3:
            mx, my = sum(xs) / n, sum(ys) / n
            sxx = sum((x - mx) ** 2 for x in xs)
            self.b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx > 1e-9 else 0.0
            self.a = my - self.b * mx
        else:
            self.b, self.a = 0.0, statistics.median(ys)
        res = [y - (self.a + self.b * x) for x, y in zip(xs, ys)]
        med = statistics.median(res)
        mad = statistics.median(abs(r - med) for r in res)
        self.sigma = max(1.4826 * mad, self.min_sigma)
        self.xs, self.ys = [], []   # baseline kept as parameters only

    def predict(self, x: float) -> float:
        return (self.a or 0.0) + self.b * (x if self.regressed else 0.0)

    def to_state(self) -> dict[str, Any]:
        return {"a": self.a, "b": self.b, "sigma": self.sigma}

    def load_state(self, st: dict[str, Any]) -> None:
        self.a, self.b, self.sigma = st.get("a"), st.get("b", 0.0), st.get("sigma")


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
        return sum(v) / len(v) if v else None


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
        self._ewma_thermal = {j: None for j in joints}
        self._ewma_load = {j: None for j in joints}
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
        return {"baseline_done": self.baseline_done,
                "models": {k: m.to_state() for k, m in self.models.items() if m.learned}}

    def load_baseline(self, st: dict[str, Any] | None) -> None:
        if not st:
            return
        for k, ms in st.get("models", {}).items():
            if k in self.models:
                self.models[k].load_state(ms)
        self.baseline_done = int(st.get("baseline_done", 0))

    @property
    def learning(self) -> bool:
        return self.baseline_done < self.cfg.baseline_windows

    # ---------------- ingest ----------------

    def ingest(self, t: float, sample: dict[str, float]) -> list[Event]:
        if self.window is None:
            self.window = _Window(t)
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
                if v is not None:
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
        if not self._coverage_ok(w, t_end):
            return []   # mostly disconnected: no judgement on half a window
        k_th = 1 - math.exp(-dt / self.cfg.thermal_tau_s)
        k_ld = 1 - math.exp(-dt / max(self.cfg.window_s, 1e-6))
        feats: dict[str, tuple[float, float]] = {}   # model -> (y, x)
        for j in self.joints:
            sp = w.mean(f"{j}.speed_abs")
            if sp is not None:
                e = self._ewma_thermal[j]
                self._ewma_thermal[j] = sp if e is None else e + (sp - e) * k_th
                e = self._ewma_load[j]
                self._ewma_load[j] = sp if e is None else e + (sp - e) * k_ld
            xt, xl = self._ewma_thermal[j], self._ewma_load[j]
            y = w.mean(f"{j}.motor_temperature")
            if y is not None and xt is not None:
                feats[f"{j}.motor_temperature"] = (y, xt)
            y = w.mean(f"{j}.effective_load_rate")
            if y is not None and xl is not None:
                feats[f"{j}.effective_load_rate"] = (y, xl)
            for feat in ("v_rms", "kurtosis"):
                y = w.mean(f"{j}.{feat}")
                if y is not None and sp is not None:
                    feats[f"{j}.{feat}"] = (y, sp)
        for f in ("cabinet_fan_speed", "temperature"):
            y = w.mean(f"controller.{f}")
            if y is not None:
                feats[f"controller.{f}"] = (y, 0.0)

        events = self._hard_limits(t_end, w)
        if self.learning:
            if not feats:
                return events      # nothing measured: this window doesn't count towards the baseline
            for name, (y, x) in feats.items():
                m = self.models.get(name)
                if m:
                    m.xs.append(x)
                    m.ys.append(y)
                    m.last_value = y
            self.baseline_done += 1
            if not self.learning:
                for m in self.models.values():
                    m.fit()
                events.append(Event(t_end, "info", "system", None,
                                    f"baseline learned from {self.baseline_done} windows; drift monitoring active",
                                    {"models": sum(m.learned for m in self.models.values())}))
            return events

        for name, (y, x) in feats.items():
            m = self.models.get(name)
            if not m or not m.learned:
                continue
            exp = m.predict(x)
            score = m.direction * (y - exp) / (m.sigma or 1.0)
            m.last_score, m.last_value, m.last_expected = round(score, 2), y, exp
            ev = self._update_level(m, score, t_end)
            if ev:
                events.append(ev)
        return events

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
            if feat not in now:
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
        scopes: dict[str, dict[str, Any]] = {}
        for m in self.models.values():
            s = scopes.setdefault(m.scope, {"level": "ok", "features": {}})
            s["features"][m.name.split(".", 1)[1]] = {
                "level": m.level, "score": m.last_score, "value": m.last_value, "expected": m.last_expected,
                "learned": m.learned}
            if LEVELS.index(m.level) > LEVELS.index(s["level"]):
                s["level"] = m.level
        for feat, msg in self.hard.items():
            s = scopes.setdefault(feat.split(".")[0], {"level": "ok", "features": {}})
            s["level"] = "alarm"
            s.setdefault("hard_limits", []).append(msg)
        return {"learning": self.learning, "baseline_done": self.baseline_done,
                "baseline_needed": self.cfg.baseline_windows, "window_s": self.cfg.window_s,
                "windows_seen": self.windows_seen, "last_window_t": self.last_window_t,
                "thresholds": {"watch_z": self.cfg.watch_z, "alarm_z": self.cfg.alarm_z,
                               "persist_windows": self.cfg.persist_windows},
                "scopes": scopes}
