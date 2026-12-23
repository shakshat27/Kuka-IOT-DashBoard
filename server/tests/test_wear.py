"""Wear from torque: checked on a simulated arm whose true parameters are known, and on the shipped real data."""

import numpy as np
import pytest

from krc_twin import wear
from krc_twin.dynamics import G, ArmGeometry, rigid_regressor
from krc_twin.profile import load_profile

GEO = wear.geometry(load_profile("kr16_2"))


def link(m, c, box):
    """Ten parameters of a solid box, about the joint."""
    c = np.array(c)
    I = m / 12 * np.diag([box[1] ** 2 + box[2] ** 2, box[0] ** 2 + box[2] ** 2, box[0] ** 2 + box[1] ** 2])
    I = I + m * (c @ c * np.eye(3) - np.outer(c, c))
    return [m, *(m * c), I[0, 0], I[0, 1], I[0, 2], I[1, 1], I[1, 2], I[2, 2]]


BODY = np.concatenate([link(60, [.1, 0, .1], [.4, .4, .4]), link(40, [.34, 0, 0], [.7, .2, .2]), link(25, [.2, .02, -.03], [.4, .2, .2]),
                       link(8, [-.1, 0, 0], [.3, .1, .1]), link(4, [.02, 0, .01], [.1, .1, .1]), link(2, [.1, 0, 0], [.1, .1, .1])])
COULOMB = np.array([20, 25, 15, 5, 4, 3.0])


def recording(seed, warm=0.0, wear_nm=0.0, joint=2, seconds=8, dt=0.004):
    r = np.random.default_rng(seed)
    t = np.arange(0, seconds, dt)
    q = dq = ddq = 0
    for k in range(1, 5):  # smooth motion that excites every joint
        w = 2 * np.pi * k * 0.17
        a, p = r.uniform(0.1, 0.35, 6) / k, r.uniform(0, 6.28, 6)
        s = np.sin(w * t[:, None] + p)
        q, dq, ddq = q + a * s, dq + a * w * np.cos(w * t[:, None] + p), ddq - a * w * w * s
    q = q + np.radians([0, -90, 90, 0, 40, 0])
    extra = np.eye(6)[joint] * wear_nm
    f = (COULOMB * (1 - 0.25 * warm) + extra) * np.tanh(dq / 0.02) + COULOMB * 0.4 * (1 - 0.4 * warm) * dq
    tau = rigid_regressor(GEO, q, dq, ddq) @ BODY + f + r.normal(0, 0.5, q.shape)
    return t, q, tau


def test_gravity_torque_of_a_simple_arm_by_hand():
    geo = ArmGeometry(np.array([[0, 1.0, 0]]), np.zeros((1, 3)), np.ones(1), np.zeros(1))
    theta = np.zeros(10)
    theta[0], theta[1] = 2.0, 2.0 * 0.5  # 2 kg, half a metre along x
    z = np.zeros((1, 1))
    tau = rigid_regressor(geo, z, z, z)[0, 0] @ theta
    assert abs(tau) == pytest.approx(2.0 * G * 0.5)


def test_profile_origins_are_added_up():
    assert GEO.origins[3] == pytest.approx([0.26 + 0.68 + 0.67, 0, 0.675 - 0.035])


def test_worn_joint_is_found_although_grease_warms_up():
    model = wear.fit_healthy(GEO, [wear.prepare(*recording(s, warm=s % 5 / 4)) for s in range(12)])
    warm = [abs(np.sin(k)) for k in range(70)]
    f = np.array([wear.friction(GEO, model, wear.prepare(*recording(100 + k, warm=warm[k], wear_nm=0 if k < 50 else 6)))
                  for k in range(70)])
    _, _, alarms = wear.detect(np.arange(70), f, wear.healthy_friction(model), (0, 40))
    assert [j for j, a in enumerate(alarms) if a is not None] == [2]
    assert 50 + wear.PERSIST - 1 <= alarms[2] <= 60


def save(path, t, q, tau):
    head = "t," + ",".join(f"q{i}" for i in range(1, 7)) + "," + ",".join(f"tau{i}" for i in range(1, 7))
    np.savetxt(path, np.c_[t, np.degrees(q), tau], delimiter=",", header=head, comments="")


def test_check_command_on_trace_files(tmp_path, capsys):
    from krc_twin.cli import main

    good, new = tmp_path / "good", tmp_path / "new"
    good.mkdir()
    new.mkdir()
    for k in range(28):
        save(good / f"{k:03}.csv", *recording(k, warm=k % 7 / 6, seconds=5))
    for k in range(9):
        save(new / f"{k:03}.csv", *recording(200 + k, warm=k % 7 / 6, wear_nm=8, joint=1, seconds=5))
    main(["wear-check", "--profile", "kr16_2", "--healthy", str(good), "--later", str(new)])
    lines = [x for x in capsys.readouterr().out.splitlines() if "ALARM" in x]
    assert len(lines) == 1 and lines[0].startswith("A2")
    with pytest.raises(SystemExit):
        main(["wear-check", "--profile", "kr16_2", "--healthy", str(new), "--later", str(good)])


@pytest.mark.parametrize("change,message", [
    (lambda t, q, tau: (t[:50], q[:50], tau[:50]), "samples"), (lambda t, q, tau: (t * 10, q, tau), "20 ms"),
    (lambda t, q, tau: (np.r_[t[:500], t[500:] + 1], q, tau), "even steps")])
def test_unusable_recordings_are_refused(change, message):
    with pytest.raises(wear.TraceError, match=message):
        wear.prepare(*change(*recording(1)))


def test_shipped_experiment_finds_the_worn_joint():
    s = wear.summary()
    unseen = [o for o in s["operations"] if o["unseen"]]
    assert s["damaged_joint"] == 3 and unseen and all(o["found"] for o in unseen)
    r = wear.replay(unseen[0]["id"])
    assert len(r["cycle"]) == len(r["share"]) <= 600 and r["cycle"] == sorted(r["cycle"])
