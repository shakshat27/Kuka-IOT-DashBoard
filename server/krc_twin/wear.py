"""Find the joint that is wearing out, from motion and motor torque alone.

1. ``fit_healthy``: identify the arm (masses, inertias, friction) from recordings of the healthy robot.
2. ``friction``: for each later recording, the extra friction torque each joint shows beyond that model.
3. ``detect``: remove what all joints share. Friction falls as grease warms up, so the other joints act as a
   thermometer. Alarm when one joint's friction rises above its limit for several recordings in a row.

The detector's settings were chosen on one operation of a real wear experiment and frozen before it was run
on the others (see docs/details.md).

KUKA's OPC UA interface doesn't offer motor torque, so on a KR C5 this needs trace files exported from the
controller. It has not been tried on a KUKA robot.
"""

from __future__ import annotations

import csv
import gzip
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from .dynamics import JOINT_PARAMS, LINK_PARAMS, ArmGeometry, regressor, smooth_sign
from .profile import RobotProfile

DATA = Path(__file__).resolve().parent / "data"
MIN_SPEED = 0.05  # rad/s; friction direction is undefined at standstill

# Frozen on operation 1053 of the ME-AD data set on 24 December 2026.
CALIBRATION = (300, 20_000)
RELATIVE_LIMIT = 0.10  # share of the joint's healthy friction at 0.5 rad/s
NOISE_LIMIT = 8.0  # robust standard deviations
PERSIST = 8  # recordings in a row
RIDGE = 0.1


class TraceError(ValueError):
    """The trace files can't be used as they are; the message says why."""


@dataclass
class Trace:
    """One recording: joint angles (rad), speeds, accelerations and motor torques (Nm), one row per sample."""
    q: np.ndarray
    dq: np.ndarray
    ddq: np.ndarray
    tau: np.ndarray


def geometry(profile: RobotProfile) -> ArmGeometry:
    """The arm as the dynamics need it. Profile origins are relative to the previous joint."""
    return ArmGeometry(np.array([j.axis for j in profile.joints]), np.cumsum([j.origin for j in profile.joints], axis=0),
                       np.array([j.sign for j in profile.joints]), np.radians([j.sign * j.offset_deg for j in profile.joints]))


def _smooth(x: np.ndarray, dt: float, cutoff_hz: float) -> np.ndarray:
    """Zero-phase Gaussian low-pass, so torque and motion stay aligned."""
    s = 0.1325 / cutoff_hz / dt  # samples; half power at the cutoff
    k = np.arange(-int(4 * s) - 1, int(4 * s) + 2)
    w = np.exp(-0.5 * (k / s) ** 2)
    pad = len(k) // 2
    ext = np.pad(x, ((pad, pad), (0, 0)), mode="reflect", reflect_type="odd")
    return np.stack([np.convolve(ext[:, i], w / w.sum(), "valid") for i in range(x.shape[1])], axis=1)


def prepare(t: np.ndarray, q: np.ndarray, tau: np.ndarray, cutoff_hz: float = 20.0) -> Trace:
    """Filter a raw recording and work out speeds and accelerations."""
    if len(t) < 100:
        raise TraceError(f"only {len(t)} samples; at least 100 are needed")
    steps = np.diff(t)
    dt = float(np.median(steps))
    if dt <= 0 or steps.max() > 1.5 * dt or steps.min() < 0.5 * dt:
        raise TraceError("the time column must rise in even steps, without gaps")
    if dt > 0.02:
        raise TraceError(f"sampled every {dt * 1000:.0f} ms; 20 ms or faster is needed")
    q, tau = _smooth(q, dt, cutoff_hz), _smooth(tau, dt, cutoff_hz)
    dq = np.gradient(q, dt, axis=0)
    ddq = np.gradient(dq, dt, axis=0)
    cut = slice(5, -5)
    return Trace(q[cut], dq[cut], ddq[cut], tau[cut])


def read_trace(path: Path, joints: int = 6) -> Trace:
    """CSV with a header: t (seconds), q1..q6 (degrees), tau1..tau6 (Nm)."""
    names = ["t", *(f"q{i + 1}" for i in range(joints)), *(f"tau{i + 1}" for i in range(joints))]
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = csv.DictReader(f)
            missing = [n for n in names if n not in (rows.fieldnames or [])]
            if missing:
                raise TraceError(f"{path.name}: missing columns {', '.join(missing)}")
            a = np.array([[float(r[n]) for n in names] for r in rows])
    except (TypeError, ValueError) as e:
        raise e if isinstance(e, TraceError) else TraceError(f"{path.name}: {e}") from None
    if len(a) == 0 or not np.isfinite(a).all():
        raise TraceError(f"{path.name}: empty, or has values that aren't numbers")
    try:
        return prepare(a[:, 0], np.radians(a[:, 1:joints + 1]), a[:, joints + 1:])
    except TraceError as e:
        raise TraceError(f"{path.name}: {e}") from None


def full_regressor(geo: ArmGeometry, x: Trace) -> np.ndarray:
    """The dynamics plus curved friction, and friction shared by the last two joints, whose gears are coupled."""
    n = geo.n
    extra = np.zeros((len(x.q), n, n + 4))
    i = np.arange(n)
    extra[:, i, i] = np.cbrt(x.dq)
    a, b = n - 2, n - 1
    extra[:, a, n], extra[:, a, n + 1] = x.dq[:, b], smooth_sign(x.dq[:, b])
    extra[:, b, n + 2], extra[:, b, n + 3] = x.dq[:, a], smooth_sign(x.dq[:, a])
    return np.concatenate([regressor(geo, x.q, x.dq, x.ddq), extra], axis=2)


def fit_healthy(geo: ArmGeometry, traces: list[Trace], ridge: float = 1e-6) -> np.ndarray:
    """Least squares over all joints and recordings, each joint weighted by its own torque range."""
    if not traces:
        raise TraceError("no healthy recordings")
    spread = np.concatenate([x.tau for x in traces]).std(axis=0)
    if (spread < 1e-9).any():
        raise TraceError(f"joint {int(np.argmin(spread)) + 1} has constant torque; every joint must move and be measured")
    size = (LINK_PARAMS + JOINT_PARAMS) * geo.n + geo.n + 4
    normal, right, count = np.zeros((size, size)), np.zeros(size), 0
    for x in traces:
        weight = (np.abs(x.dq) > MIN_SPEED) / spread
        Y = (full_regressor(geo, x) * weight[:, :, None]).reshape(-1, size)
        normal += Y.T @ Y
        right += Y.T @ (x.tau * weight).ravel()
        count += len(Y)
    # Many parameters can't be told apart from motion; the small ridge picks one of the equal solutions.
    scale = np.sqrt(np.diag(normal) / count) + 1e-9
    return np.linalg.solve(normal / count / np.outer(scale, scale) + ridge * np.eye(size), right / count / scale) / scale


def friction(geo: ArmGeometry, model: np.ndarray, x: Trace) -> np.ndarray:
    """Extra friction torque (Nm) per joint beyond the healthy model; NaN for a joint that barely moved."""
    left = x.tau - full_regressor(geo, x) @ model
    out = np.full(geo.n, np.nan)
    for j in range(geo.n):
        moving = np.abs(x.dq[:, j]) > MIN_SPEED
        s = np.sign(x.dq[moving, j])
        if moving.sum() >= 30:
            both_ways = np.unique(s).size == 2  # otherwise friction and a constant offset look the same
            A = np.c_[s, np.ones(len(s))] if both_ways else s[:, None]
            out[j] = np.linalg.lstsq(A, left[moving, j], rcond=None)[0][0]
    return out


def healthy_friction(model: np.ndarray, joints: int = 6, speed: float = 0.5) -> np.ndarray:
    """Friction torque of each joint in the healthy model, at one speed (rad/s)."""
    base, curved = LINK_PARAMS * joints, (LINK_PARAMS + JOINT_PARAMS) * joints
    j = np.arange(joints)
    return model[base + JOINT_PARAMS * j + 1] + model[base + JOINT_PARAMS * j + 2] * speed + model[curved + j] * np.cbrt(speed)


def detect(cycle: np.ndarray, f: np.ndarray, healthy: np.ndarray, calibration: tuple[int, int] = CALIBRATION,
           persist: int = PERSIST) -> tuple[np.ndarray, np.ndarray, list[int | None]]:
    """Rise of each joint's friction above what the other joints explain, its limit, and the first alarm (row number)."""
    m = (cycle >= calibration[0]) & (cycle < calibration[1])
    n = f.shape[1]
    if m.sum() < 2 * n:
        raise TraceError(f"{int(m.sum())} healthy recordings to calibrate on; at least {2 * n} are needed")
    rise, limit, alarms = np.zeros_like(f), np.zeros(n), []
    for j in range(n):
        others = np.delete(f, j, axis=1)
        A = others - others[m].mean(axis=0)
        level = f[m, j].mean()
        w = np.linalg.solve(A[m].T @ A[m] + RIDGE * m.sum() * np.eye(n - 1), A[m].T @ (f[m, j] - level))
        rise[:, j] = f[:, j] - level - A @ w
        noise = 1.4826 * np.median(np.abs(rise[m, j] - np.median(rise[m, j])))
        limit[j] = max(NOISE_LIMIT * noise, RELATIVE_LIMIT * abs(healthy[j]))
        over = ((rise[:, j] > limit[j]) & (cycle >= calibration[0])).astype(int)
        run = np.convolve(over, np.ones(persist), "full")[:len(cycle)] >= persist
        alarms.append(int(np.argmax(run)) if run.any() else None)
    return rise, limit, alarms


# ---------------- the real wear experiment that ships with krc-twin ----------------


@lru_cache(maxsize=1)
def experiment() -> dict:
    """Friction per recording, worked out from ME-AD (CC BY-SA 4.0). See data/README.md."""
    meta = json.loads((DATA / "mead_friction.json").read_text(encoding="utf-8"))
    with gzip.open(DATA / "mead_friction.csv.gz", "rt", encoding="utf-8") as f:
        a = np.loadtxt(f, delimiter=",", skiprows=1)
    healthy = np.array(meta["healthy_friction_nm"])
    runs = {}
    for op in meta["operations"]:
        x = a[a[:, 0] == int(op)]
        cycle, f_ = x[:, 1].astype(int), x[:, 2:]
        rise, limit, alarms = detect(cycle, f_, healthy)
        runs[op] = {"cycle": cycle, "rise": rise, "limit": limit, "alarm": [None if i is None else int(cycle[i]) for i in alarms]}
    return {"meta": meta, "runs": runs}


def summary() -> dict:
    e = experiment()
    bad = e["meta"]["damaged_joint"] - 1
    return {**{k: e["meta"][k] for k in ("robot", "source", "license", "designed_on", "damaged_joint", "not_judged")},
            "operations": [{"id": op, "unseen": op != e["meta"]["designed_on"], "recordings": len(r["cycle"]),
                            "last_cycle": int(r["cycle"][-1]), "alarm": r["alarm"], "found": r["alarm"][bad] is not None,
                            "false_alarms": [j + 1 for j, a in enumerate(r["alarm"]) if a is not None and j != bad]}
                           for op, r in e["runs"].items()]}


def replay(op: str, points: int = 600) -> dict:
    """Friction rise as a share of each joint's limit (1 = limit). Thinned to block medians for drawing."""
    r = experiment()["runs"][op]
    share = r["rise"] / r["limit"]
    blocks = np.array_split(np.arange(len(share)), min(points, len(share)))
    return {"id": op, "cycle": [int(r["cycle"][b[-1]]) for b in blocks],
            "share": [[round(float(v), 3) for v in np.median(share[b], axis=0)] for b in blocks],
            "limit_nm": [round(float(v), 2) for v in r["limit"]], "alarm": r["alarm"]}


def check(profile: RobotProfile, healthy: Path, later: Path) -> dict:
    """Fit on one folder of trace files, calibrate on it too, then judge the files of a second folder in name order."""
    geo = geometry(profile)
    good, new = (sorted(p for p in Path(d).glob("*.csv")) for d in (healthy, later))
    if len(good) < 24 or not new:
        raise TraceError(f"found {len(good)} healthy and {len(new)} later CSV files; at least 24 healthy ones and 1 later one are needed")
    traces = [read_trace(p, geo.n) for p in good]
    # Every other file fits the model and the rest calibrate it, so the noise isn't underestimated.
    model = fit_healthy(geo, traces[::2])
    f = np.array([friction(geo, model, x) for x in traces[1::2]] + [friction(geo, model, read_trace(p, geo.n)) for p in new])
    if np.isnan(f).any():
        raise TraceError(f"joint {int(np.argwhere(np.isnan(f))[0][1]) + 1} hardly moves in some recordings; use a motion that moves every joint")
    count = len(good) // 2
    persist = min(PERSIST, len(new))
    rise, limit, alarms = detect(np.arange(len(f)), f, healthy_friction(model, geo.n), (0, count), persist)
    return {"recordings": len(new), "in_a_row": persist, "joints": [
        {"joint": profile.joints[j].name, "rise_nm": round(float(np.median(rise[-persist:, j])), 2), "limit_nm": round(float(limit[j]), 2),
         "alarm_at": None if alarms[j] is None else (new[alarms[j] - count].name if alarms[j] >= count else "healthy recordings")}
        for j in range(geo.n)]}
