# Node IDs observed on real hardware

These node IDs were read from a real KUKA controller (a KR C4 or KR C5, not recorded; robot
remembered as a KR 16) in June 2025
by the original `opc_server.py` prototype. They are the **only** hardware-verified facts in this
project. Do not "correct" them from documentation or memory: if a controller disagrees, add a
new profile in `server/config/` instead of editing these.

Endpoint used: `opc.tcp://172.30.0.10:4840`, username auth (`OpcUaOperator` user).

## Robot data (namespace index 8, string ids)

| Signal | Node ID |
|---|---|
| Axis n actual position (n = 1..6) | `ns=8;s=5001.Robot.Axes.A{n}.ParameterSet.ActualPosition` |
| Axis n motor temperature (n = 1..6) | `ns=8;s=5001.Robot.PowerTrains.PTA{n}.Motor_1.ParameterSet.MotorTemperature` |

`5001` is believed to be the motion-device instance id; it may differ on other controllers.

## Device data (namespace index 7, numeric ids)

| Signal | Node ID | Notes |
|---|---|---|
| Manufacturer | `ns=7;i=19093` | returned a `LocalizedText` |
| Model | `ns=7;i=19095` | returned a `LocalizedText` |
| Current user level | `ns=7;i=19108` | |
| Components folder | `ns=7;i=5102` | children = robot components (browsed by display name) |

## Not verified

- Namespace **URIs** were never recorded, only indices. Indices are assigned by the server and
  are not guaranteed to be stable across controllers or firmware versions. Run
  `krc-twin probe` against a controller to dump its namespace array and fill in the URIs.
- Engineering units of `ActualPosition` (assumed degrees, which is KUKA's convention for axes
  A1–A6) were not read from the server.
- The prototype also tried `get_node("")` for uptime. That is not a valid node id and was dropped.

## Not observed

Speed, acceleration, effective load rate, brake state, controller data (cabinet temperature, fans,
energy, power-on time) and safety states were **not** read on hardware. krc-twin looks them up by
their OPC 40010-1 BrowseName relative to the nodes above, and reports any it can't find as
"not offered".
