"""Inverse dynamics of a 6-axis arm, written as a linear regression.

The torque a joint needs is linear in the unknown physical parameters::

    tau = Y(q, dq, ddq) @ theta

``theta`` holds, per link, mass, first moments and inertia (10 numbers), and per joint the motor
inertia, Coulomb friction, viscous friction and a constant offset. ``Y`` depends only on the motion
and on the arm's lengths and axis directions. So a healthy robot can be identified with least squares
from ordinary production motion, and friction can afterwards be re-estimated on its own.

Everything is computed in the base frame with plain vector algebra, for many samples at once.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

G = 9.80665
LINK_PARAMS = 10  # m, m*cx, m*cy, m*cz, Ixx, Ixy, Ixz, Iyy, Iyz, Izz (about the joint, link frame)
JOINT_PARAMS = 4  # motor inertia, Coulomb friction, viscous friction, offset


@dataclass
class ArmGeometry:
    """Axis directions and joint positions with every joint angle at zero."""

    axes: np.ndarray  # (n, 3) unit vectors
    origins: np.ndarray  # (n, 3) metres
    sign: np.ndarray = field(default_factory=lambda: np.ones(6))
    offset: np.ndarray = field(default_factory=lambda: np.zeros(6))

    @property
    def n(self) -> int:
        return len(self.axes)


def _rot(axis: np.ndarray, angle: np.ndarray) -> np.ndarray:
    """Rotation matrices (N, 3, 3) about a fixed axis."""
    x, y, z = axis
    k = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    return np.eye(3) + np.sin(angle)[:, None, None] * k + (1 - np.cos(angle))[:, None, None] * (k @ k)


def smooth_sign(dq: np.ndarray, eps: float = 0.02) -> np.ndarray:
    """Coulomb friction direction, without a jump at standstill where it is undefined."""
    return np.tanh(dq / eps)


def rigid_regressor(geo: ArmGeometry, q: np.ndarray, dq: np.ndarray, ddq: np.ndarray) -> np.ndarray:
    """(N, n, 10 n): joint torque per unit of each link parameter."""
    q, dq, ddq = q * geo.sign + geo.offset, dq * geo.sign, ddq * geo.sign
    N, n = q.shape
    R = np.broadcast_to(np.eye(3), (N, 3, 3))
    o = np.zeros((N, 3))
    prev = np.zeros(3)
    w = np.zeros((N, 3))
    dw = np.zeros((N, 3))
    a = np.tile([0.0, 0.0, G], (N, 1))  # gravity as an upward acceleration of the base
    zs, os_, Rs, ws, dws, as_ = [], [], [], [], [], []
    for i in range(n):
        r = np.einsum("nij,j->ni", R, geo.origins[i] - prev)
        a = a + np.cross(dw, r) + np.cross(w, np.cross(w, r))
        o = o + r
        z = np.einsum("nij,j->ni", R, geo.axes[i])
        dw = dw + z * ddq[:, i:i + 1] + np.cross(w, z * dq[:, i:i + 1])
        w = w + z * dq[:, i:i + 1]
        R = R @ _rot(geo.axes[i], q[:, i])
        prev = geo.origins[i]
        for lst, v in ((zs, z), (os_, o), (Rs, R), (ws, w), (dws, dw), (as_, a)):
            lst.append(v)
    Y = np.zeros((N, n, LINK_PARAMS * n))
    e = np.eye(3)
    for j in range(n):
        Rj, wj, dwj, aj = Rs[j], ws[j], dws[j], as_[j]
        F = np.zeros((N, 3, LINK_PARAMS))
        M = np.zeros((N, 3, LINK_PARAMS))  # about joint j's origin
        F[:, :, 0] = aj
        for k in range(3):  # first moments
            c = Rj[:, :, k]
            F[:, :, 1 + k] = np.cross(dwj, c) + np.cross(wj, np.cross(wj, c))
            M[:, :, 1 + k] = np.cross(c, aj)
        for col, (r_, c_) in enumerate(((0, 0), (0, 1), (0, 2), (1, 1), (1, 2), (2, 2))):
            s = np.outer(e[r_], e[c_])
            s = s if r_ == c_ else s + s.T
            I = Rj @ s @ np.swapaxes(Rj, 1, 2)
            Iw = np.einsum("nij,nj->ni", I, wj)
            M[:, :, 4 + col] = np.einsum("nij,nj->ni", I, dwj) + np.cross(wj, Iw)
        for i in range(j + 1):
            arm = os_[j] - os_[i]
            tot = M + np.cross(arm[:, :, None], F, axisa=1, axisb=1, axisc=1)
            Y[:, i, LINK_PARAMS * j:LINK_PARAMS * (j + 1)] = np.einsum("ni,nik->nk", zs[i], tot) * geo.sign[i]
    return Y


def joint_regressor(dq: np.ndarray, ddq: np.ndarray) -> np.ndarray:
    """(N, n, 4 n): motor inertia, Coulomb, viscous and offset of each joint."""
    N, n = dq.shape
    Y = np.zeros((N, n, JOINT_PARAMS * n))
    i = np.arange(n)
    Y[:, i, JOINT_PARAMS * i] = ddq
    Y[:, i, JOINT_PARAMS * i + 1] = smooth_sign(dq)
    Y[:, i, JOINT_PARAMS * i + 2] = dq
    Y[:, i, JOINT_PARAMS * i + 3] = 1.0
    return Y


def regressor(geo: ArmGeometry, q: np.ndarray, dq: np.ndarray, ddq: np.ndarray) -> np.ndarray:
    return np.concatenate([rigid_regressor(geo, q, dq, ddq), joint_regressor(dq, ddq)], axis=2)
