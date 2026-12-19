"""Pure unit tests: node map, profile/kinematics, recorder, read-only guarantee."""

import math
import re
from pathlib import Path

import pytest

from krc_twin.config import load_settings
from krc_twin.nodemap import NodeMapError, build_node_map, expand
from krc_twin.profile import ProfileError, forward_kinematics, load_profile
from krc_twin.recorder import Frame, Recorder, RecordingError, motion_stats

NS = [f"urn:ns{i}" for i in range(10)]


def test_observed_node_ids_are_reproduced_exactly():
    nm = build_node_map(load_settings(), NS)
    assert nm.signals["joint.A1.position"].node_id == "ns=8;s=5001.Robot.Axes.A1.ParameterSet.ActualPosition"
    assert nm.signals["joint.A6.motor_temperature"].node_id == \
        "ns=8;s=5001.Robot.PowerTrains.PTA6.Motor_1.ParameterSet.MotorTemperature"
    assert nm.signals["device.manufacturer"].node_id == "ns=7;i=19093"
    assert nm.signals["device.model"].node_id == "ns=7;i=19095"
    assert nm.signals["device.user_level"].node_id == "ns=7;i=19108"
    assert nm.components_folder == "ns=7;i=5102"
    assert len(nm.subscribed) == 12


def test_fallback_index_must_exist():
    with pytest.raises(NodeMapError, match="fallback index 8"):
        build_node_map(load_settings(), NS[:5])


def test_expand_rejects_unknown_placeholders():
    with pytest.raises(NodeMapError):
        expand("{nope};s=x", {"robot": 8})
    with pytest.raises(NodeMapError):
        expand("{robot};s=A{n}", {"robot": 8})  # {n} outside joint context


def test_profile_home_pose_kinematics():
    p = load_profile("kr6_r900_sixx")
    pts = forward_kinematics(p, list(p.home_deg))
    # home: upper arm vertical, forearm horizontal
    assert pts[2] == pytest.approx((0.025, 0, 0.855), abs=1e-9)    # A3 frame
    assert pts[-1] == pytest.approx((0.525, 0, 0.890), abs=1e-9)   # flange
    # A1 rotation moves the flange around the base without changing height
    pts2 = forward_kinematics(p, [90, -90, 90, 0, 0, 0])
    assert math.hypot(pts2[-1][0], pts2[-1][1]) == pytest.approx(0.525, abs=1e-9)
    assert pts2[-1][2] == pytest.approx(0.890, abs=1e-9)


def test_profile_calibration_and_limits():
    a2 = load_profile("kr6_r900_sixx").joint("A2")
    assert a2.to_twin_rad(-90) == pytest.approx(-math.pi / 2)
    assert a2.within_limits(-190) and not a2.within_limits(46)


def test_profile_ids_are_validated():
    with pytest.raises(ProfileError):
        load_profile("../../etc/passwd")
    with pytest.raises(ProfileError):
        load_profile("does_not_exist")


def _frames(n=50):
    out = []
    for i in range(n):
        q = [float(i), -90.0, 90.0, 0.0, 0.0, 0.0]
        out.append(Frame(t=1000 + i * 0.05, stale=(i == 10), q_deg=q if i != 20 else [None] + q[1:],
                         temp_c=[30.0] * 6))
    return out


def test_recorder_roundtrip_and_twin_export(tmp_path):
    joints = [f"A{n}" for n in range(1, 7)]
    r = Recorder(tmp_path, joints)
    meta = r.start("Pick & Place #1", {"robot_profile": "kr6_r900_sixx"})
    assert re.match(r"^\d{8}T\d{6}Z-pick-place-1$", meta["id"])
    with pytest.raises(RecordingError):
        r.start("again", {})
    for f in _frames():
        r.tick(f)
    done = r.stop()
    assert done["frames"] == 50 and done["incomplete_frames"] == 2
    back = list(r.frames(meta["id"]))
    assert len(back) == 50 and back[20].q_deg[0] is None and back[10].stale
    text, kept, dropped = r.export_twin_csv(meta["id"], load_profile("kr6_r900_sixx"))
    assert (kept, dropped) == (48, 2)
    lines = text.strip().splitlines()
    assert lines[0] == "t,A1_rad,A2_rad,A3_rad,A4_rad,A5_rad,A6_rad"
    assert lines[1].startswith("0.0000,0.000000,-1.570796,1.570796")
    assert [m["id"] for m in r.list()] == [meta["id"]]


def test_recorder_survives_truncated_last_line(tmp_path):
    r = Recorder(tmp_path, [f"A{n}" for n in range(1, 7)])
    meta = r.start("crash", {})
    for f in _frames(5):
        r.tick(f)
    r.stop()
    p = tmp_path / f"{meta['id']}.csv"
    p.write_text(p.read_text() + "1005.0,0,1.0,2.0", encoding="utf-8")  # half-written row
    assert len(list(r.frames(meta["id"]))) == 5


@pytest.mark.parametrize("rid", ["../secrets", "..\\x", "20261219T000000Z/../../x", "a" * 80])
def test_recording_ids_cannot_escape_directory(tmp_path, rid):
    with pytest.raises(RecordingError):
        Recorder(tmp_path, ["A1"]).meta(rid)


def test_motion_stats():
    s = motion_stats(_frames(), [f"A{n}" for n in range(1, 7)])
    assert s["complete"] == 48
    assert s["A1"]["max_deg"] == 49.0
    assert s["A1"]["peak_speed_dps"] == pytest.approx(20.0, rel=0.05)


FORBIDDEN = [r"\.write_value\(", r"\.write_attribute", r"\.write_params\(", r"\.call_method\(",
             r"\.call\(", r"add_nodes\(", r"delete_nodes\(", r"\.set_value\(", r"\.write\("]


def test_bridge_code_never_writes_to_the_controller():
    """Read-only is a hard guarantee: no write or method call may appear outside the simulator."""
    pkg = Path(__file__).resolve().parent.parent / "krc_twin"
    offenders = []
    for path in pkg.rglob("*.py"):
        if path.name == "fakekrc.py":
            continue  # the simulator writes to its own address space
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            code = line.split("#", 1)[0]
            if any(re.search(p, code) for p in FORBIDDEN):
                offenders.append(f"{path.name}:{i}: {line.strip()}")
    assert not offenders, "write/method-call found in bridge code:\n" + "\n".join(offenders)
