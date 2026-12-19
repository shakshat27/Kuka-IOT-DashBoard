"""Robot kinematic profiles: joint calibration (controller degrees -> twin radians) and forward kinematics."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

PROFILES_DIR = Path(__file__).resolve().parent / "profiles"


@dataclass(frozen=True)
class JointCal:
    name: str
    origin: tuple[float, float, float]
    axis: tuple[float, float, float]
    limits_deg: tuple[float, float]
    sign: float = 1.0
    offset_deg: float = 0.0
    max_speed_dps: float | None = None

    def to_twin_rad(self, controller_deg: float) -> float:
        """Controller axis value (deg) -> twin joint angle (rad) in this profile's convention."""
        return math.radians(self.sign * (controller_deg + self.offset_deg))

    def within_limits(self, controller_deg: float) -> bool:
        lo, hi = self.limits_deg
        return lo <= controller_deg <= hi


@dataclass(frozen=True)
class RobotProfile:
    id: str
    name: str
    verified: bool
    note: str
    joints: tuple[JointCal, ...]
    flange: tuple[float, float, float]
    home_deg: tuple[float, ...]
    raw: dict

    def joint(self, name: str) -> JointCal:
        for j in self.joints:
            if j.name == name:
                return j
        raise KeyError(name)


class ProfileError(ValueError):
    pass


@lru_cache(maxsize=16)
def load_profile(profile_id: str) -> RobotProfile:
    if not profile_id.replace("_", "").isalnum():
        raise ProfileError(f"invalid profile id {profile_id!r}")
    path = PROFILES_DIR / f"{profile_id}.json"
    if not path.is_file():
        raise ProfileError(f"unknown robot profile {profile_id!r} (looked in {PROFILES_DIR})")
    raw = json.loads(path.read_text(encoding="utf-8"))
    joints = []
    for j in raw["joints"]:
        axis = tuple(float(a) for a in j["axis"])
        norm = math.sqrt(sum(a * a for a in axis))
        if norm == 0:
            raise ProfileError(f"{profile_id}: joint {j['name']} has a zero axis")
        lo, hi = j["limits_deg"]
        if lo >= hi:
            raise ProfileError(f"{profile_id}: joint {j['name']} limits are inverted")
        joints.append(JointCal(
            name=j["name"], origin=tuple(float(v) for v in j["origin"]),
            axis=tuple(a / norm for a in axis), limits_deg=(float(lo), float(hi)),
            sign=float(j.get("sign", 1)), offset_deg=float(j.get("offset_deg", 0)),
            max_speed_dps=float(j["max_speed_dps"]) if j.get("max_speed_dps") else None))
    return RobotProfile(
        id=raw["id"], name=raw["name"], verified=bool(raw.get("verified", False)),
        note=raw.get("note", ""), joints=tuple(joints),
        flange=tuple(float(v) for v in raw.get("flange", [0, 0, 0])),
        home_deg=tuple(float(v) for v in raw.get("home_deg", [0] * len(joints))), raw=raw)


# --- forward kinematics (pure python, 4x4 homogeneous matrices as nested lists) ---

def _rot(axis: tuple[float, float, float], angle: float) -> list[list[float]]:
    x, y, z = axis
    c, s, C = math.cos(angle), math.sin(angle), 1 - math.cos(angle)
    return [
        [c + x * x * C, x * y * C - z * s, x * z * C + y * s, 0.0],
        [y * x * C + z * s, c + y * y * C, y * z * C - x * s, 0.0],
        [z * x * C - y * s, z * y * C + x * s, c + z * z * C, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _trans(v: tuple[float, float, float]) -> list[list[float]]:
    return [[1, 0, 0, v[0]], [0, 1, 0, v[1]], [0, 0, 1, v[2]], [0, 0, 0, 1]]


def _mul(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def forward_kinematics(profile: RobotProfile, controller_deg: list[float]) -> list[tuple[float, float, float]]:
    """Positions of each joint frame and the flange in the base frame (metres)."""
    if len(controller_deg) != len(profile.joints):
        raise ValueError(f"expected {len(profile.joints)} joint values, got {len(controller_deg)}")
    T = [[1.0, 0, 0, 0], [0, 1.0, 0, 0], [0, 0, 1.0, 0], [0, 0, 0, 1.0]]
    points = []
    for jc, q in zip(profile.joints, controller_deg):
        T = _mul(T, _trans(jc.origin))
        points.append((T[0][3], T[1][3], T[2][3]))
        T = _mul(T, _rot(jc.axis, jc.to_twin_rad(q)))
    T = _mul(T, _trans(profile.flange))
    points.append((T[0][3], T[1][3], T[2][3]))
    return points
