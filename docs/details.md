# krc-twin: details

How it works and why. To install and start it, see the [README](../README.md).

```
 KUKA KR C5 (DeviceConnector,              krc-twin bridge (Python)                    dashboard (Next.js)
 OPC 40010 Robotics model)                ┌──────────────────────────────┐             ┌──────────────────────┐
 ┌──────────────────────┐  one session,   │ status codes kept per value  │  WebSocket  │ Twin tab             │
 │ axes: position, speed ├─ subscription ─►│ liveness / stale detection   ├────────────►│  3D twin, axes,      │
 │ motors: temp, load    │  + heartbeat   │ reconnect w/ backoff         │  20 Hz      │  record / replay     │
 │ controller, safety    │                │ 40010 discovery by name      │             │ Health tab           │
 └──────────────────────┘   READ ONLY     │ recorder → CSV / twin export │◄── REST ────┤  per-axis health,    │
 ┌──────────────────────┐                 │ trend store (SQLite)         │             │  trends, events,     │
 │ vibration sensors     ├─ 2nd session ──►│ health engine (drift vs     │             │  vibration           │
 │ (edge, OPC UA)        │                │  healthy baseline)           │             └──────────────────────┘
 └──────────────────────┘                 └──────────────────────────────┘
```

## Validation status (read this first)

- The position and motor-temperature node IDs come from a **real KUKA controller** (June 2025, see [docs/observed_nodes.md](observed_nodes.md)). The cabinet was a KR C4 or KR C5 (not recorded); this project targets the **KR C5**.
- The condition signals (speed, load rate, brake, controller and safety data) are the optional variables of the **OPC 40010-1 Robotics companion spec**, which the KR C5 DeviceConnector implements. They were **not** observed on hardware, so they are found by their standard BrowseName next to the observed nodes, never by guessed node IDs, and anything the controller doesn't offer is shown as "not offered", not as an error.
- Everything has been tested against a **simulated KR C5** that serves the observed node IDs at the same namespace indices (plus the 40010 variables at arbitrary IDs, so discovery is really exercised), behind username auth. It has **not** been re-verified on a controller.
- The twin geometry is a **KR 16-2** from the ROS-Industrial model and is marked **unverified**: the robot was remembered as a "KR 16 R1400", which doesn't appear to exist (the current KR 16 is the R1610). Check the nameplate.
- No performance numbers are claimed beyond the test suite below.

## Hardening: what changed from the 2025 prototype

| Prototype (`opc_server.py` + v0 dashboard) | krc-twin |
|---|---|
| New OPC UA session for **every HTTP poll** (every 2 s, per browser tab): exhausts controller session slots | One persistent session per bridge, data through a subscription |
| Errors turned into `None` or hidden | Every value carries its OPC UA StatusCode; Bad values are shown as Bad and the twin holds the last good pose |
| No idea whether data was fresh | Two proofs of life: the server answers a heartbeat, and the subscription still publishes. Values are flagged stale when either stops, and values from before a reconnect don't count as Good until sent again. A robot standing still is **not** stale (tested) |
| Crash or hang on network loss | Reconnect with exponential backoff and jitter; namespaces re-resolved after each reconnect |
| Endpoint and password hardcoded in source | YAML profile + credentials only from environment variables |
| Namespace indices hardcoded | Looked up by URI when known, observed index as fallback, resolution shown in the UI |
| Units assumed | `EngineeringUnits` read from the server; radians converted; "unit assumed" shown when the server gives none; a unit the bridge doesn't know makes the value not Good instead of being taken for degrees |
| Fake stats, fake charts, `alert()` buttons | Nothing on screen is invented |
| — | Strictly read-only: every OPC UA client is a `ReadOnlyClient` that refuses to send anything but connect, browse, read and subscribe requests (`readonly.py`). Tested by trying to write to a node that the simulated controller *would* let it write |
| — | API binds to localhost; refuses non-local binding without `KRC_TWIN_API_TOKEN`; path-traversal-safe recording IDs; browser requests from other websites refused (WebSocket and POST; `KRC_TWIN_CORS` lists the allowed origins) |

## Predictive maintenance (condition monitoring)

**What it does**: every window (60 s by default) it turns raw samples into features per axis and for the controller, compares each with what *this* robot did when healthy *under the same load*, and raises WATCH (4σ) or ALARM (6σ) when the difference holds for 3 windows in a row. It clears with the same persistence, so it doesn't flicker. Windows that can't be judged are skipped: they neither raise nor clear anything.

| Feature | Compared against | Catches |
|---|---|---|
| Motor temperature | speed averaged with the motor's thermal time constant, minus what the other motors' temperatures did | friction (gearbox, bearing, brake drag), cooling loss |
| Effective load rate | speed in the same window | rising friction, payload change |
| Vibration RMS (per gearbox) | speed in the same window | wear, misalignment, imbalance |
| Vibration kurtosis | its healthy level (≈ 3) | impacts from pitting or a damaged tooth (early) |
| Cabinet fan speed, cabinet temperature | healthy level (temperature: minus what the motors' temperatures did) | clogged filter, failing fan |

Hard limits (motor ≥ 110 °C, load ≥ 100 %, cabinet ≥ 55 °C) alarm regardless of the baseline.

**Why "against load" rather than fixed thresholds**: a motor is hotter on a fast cycle than a slow one, and a gearbox vibrates more at speed. Fixed thresholds either miss wear or false-alarm every time the program changes. The baseline is a least-squares line of the feature against its load regressor, with a noise estimate from the median absolute deviation and the 95th percentile, so that a break which happens every shift counts as normal. It is learned once per controller endpoint (240 windows = 4 h of *moving*, after about 25 min of thermal warm-up, by default), stored in SQLite and survives restarts, as do raised alarms. **Relearn baseline** after maintenance or a program change.

**When it does not judge**, it says so instead of showing OK:
- *outside learned range*: the robot runs at speeds the baseline never saw (a new or faster program). The line would be a guess there. Relearn.
- *building history*: a motor's temperature depends on the last half hour or so, which is unknown after a bridge start or a long gap.
- *no data*: less than half of the window had Good, fresh samples.
- An axis is **OK** only when all its features were judged, **PARTIAL** when some were, **UNKNOWN** when none were.

After a baseline from one steady program the learned range is narrow (about ±5 % of the speed), so expect PARTIAL or UNKNOWN as soon as the cycle time changes.

**Room temperature** heats all motors and the cabinet together, so the median deviation of the other motors is subtracted. The price is that a fault heating *every* axis equally is only caught by the hard limits. The correction needs at least three other motors with a temperature.

**What it does not do**: no remaining-useful-life number. That needs run-to-failure data from these robots, which nobody here has. It can say honestly "A3 now behaves measurably differently from how it did when healthy, by this much, since then".

**Vibration needs added hardware**. OPC 40010 has no vibration, torque or current variables, and the KR C5 doesn't publish them. Mount an accelerometer per gearbox of interest (for example an IO-Link vibration sensor that computes v-RMS, a-peak and kurtosis on the sensor), put it behind an OPC UA gateway, and add it under `external_sources` in the config (there's a commented example). It runs on its own session, so a sensor failure never touches the controller link. Without one, the Health tab says "no vibration sensor configured" and the other features still work.

**Trends**: all Good, fresh numeric values are stored as per-minute min/mean/max in `server/data/condition.sqlite` (kept 365 days), with an event log of every health state change.

**Tested** (offline, hours of simulated robot time; see `tests/test_condition.py`):
- three 10-hour healthy runs with different seeds raise **zero** alerts
- so do healthy runs with a faster program, a hall that warms up by 6 °C, breaks with the configured thermal time constant off by a factor of 2 or 3, and a bridge restart next to hot motors
- A3 wear is still found, on A3 only, with those breaks and the warming hall
- the same holds without `ActualSpeed`, with speed derived from position
- gearbox wear on A3 alarms on **A3 only**, within the first half of the wear ramp, on vibration RMS, temperature and kurtosis
- a failing cabinet fan alarms on the controller only
- hard limits alarm once and clear once
- the baseline survives a restart

These numbers describe the detector against this simulator's fault model, not against real gearbox failures.

## Finding a worn joint from torque

`server/krc_twin/wear.py` needs only joint angles and motor torques.

1. **Healthy model.** `dynamics.py` writes the arm's equations of motion as a linear regression: torque = Y(motion) x parameters. Masses, inertias and friction then come from least squares on ordinary motion of the healthy robot.
2. **Friction per recording.** What the model doesn't explain is split into a part that opposes motion (extra friction) and a constant.
3. **Shared changes removed.** Friction falls as grease warms up, in all joints at once. Each joint's friction is predicted from the other five, and only the difference counts.
4. **Alarm** when that difference stays above the joint's limit for 8 recordings in a row. The limit is 10% of the joint's healthy friction or 8 robust standard deviations of its healthy noise, whichever is larger.

### Tested on a real gearbox failure

ME-AD (MERL, [doi.org/10.5281/zenodo.20817530](https://doi.org/10.5281/zenodo.20817530), CC BY-SA 4.0) recorded a Mitsubishi RV-7FM-D1-S15 whose joint 3 gearbox had its grease removed, over about 55,000 cycles and 16 motions. The settings above were chosen on motion 1053 and then frozen, and nothing was changed after looking at the other 15.

| Motion | Joint 3 alarm at cycle | Cycles before the end | False alarms |
|---|---|---|---|
| 1050 | 53,781 | 1,160 | none |
| 1051 | 53,940 | 1,000 | none |
| 1052 | 53,659 | 1,280 | joint 6 at 33,103 |
| 1053 (used for tuning) | 53,815 | 1,123 | none |
| 1100 | 54,077 | 929 | joint 1 at 54,837 |
| 1101 | 54,156 | 849 | none |
| 1102 | 54,077 | 929 | joint 1 at 54,357 |
| 1103 | 54,157 | 849 | none |

So the worn joint was found in 7 of 7 unseen motions, with a false alarm in 3. Motions 1100 to 1103 run at twice the speed of the one the healthy model came from. Both joint 1 alarms came after the joint 3 alarm.

**Eight motions could not be judged.** The 2000 to 2500, 3000 and 3100 recordings are short partial motions in which joint 4 stands still, and the detector needs all six joints. In four of them the other five joints do move. Run afterwards on those five joints with the same settings, the detector gave no alarm at all. Their recordings stop near cycle 41,000. In the full motions nothing is wrong at that point either, but the two counts may not be comparable, so this counts neither for nor against the method.

Limits of this result:

- It is one robot and one failure, seen through 16 motions of the same life. It isn't 16 independent tests.
- The warning comes late: 850 to 1,280 cycles before the end of the experiment, about 2% of the robot's life.
- The first 20,000 cycles are used to learn what healthy looks like.
- Removing the grease wears a gearbox differently from normal ageing.

`server/tools/build_mead_friction.py` rebuilds the shipped numbers from the public data.

## How the simulator makes its data

`server/krc_twin/sim_model.py`, a plain step function, so tests can run hours of robot time in seconds:
- **Motion**: a 7-waypoint pick-and-place cycle within KR 16 limits, minimum-jerk between waypoints, with dwell. Speed and acceleration are its derivatives.
- **Motor temperature**: first-order thermal model, heat from speed minus cooling towards 30 °C ambient.
- **Effective load rate** (% of continuous rating): follows smoothed speed.
- **Vibration** (A1–A3 gearboxes, separate "sensor" server): RMS velocity rising with speed, crest/peak, kurtosis ≈ 3 when healthy; all with noise.
- **Controller**: cabinet temperature, fan speeds, energy and power-on counters, safety states.
- **Wear** (injected): a gearbox fault raises friction heat, load, vibration RMS and kurtosis on one axis; a fan fault slows the cabinet fan and warms the cabinet. Each ramps in over a set time.

## Real hardware runbook

1. **Network**: put the bridge PC on the KRC's OPC UA network (the prototype used `172.30.0.10:4840`).
2. **Credentials**, never in files:
   ```powershell
   $env:KRC_OPCUA_USER = "OpcUaOperator"
   $env:KRC_OPCUA_PASSWORD = "<password>"
   ```
3. **Probe first** (read-only). Dumps the namespace array and address space:
   ```powershell
   server\.venv\Scripts\krc-twin probe --out probe.json
   ```
   Copy the namespace **URIs** for the robot and device namespaces into `server/config/krc5.yaml` (`namespaces.*.uri`), so a renumbering can't silently point you at the wrong nodes. The probe output also shows which OPC 40010 condition variables this controller offers; the dashboard's "What this controller offers" card shows the same after connecting.
4. **Security**: the default is `security: None`, which sends the password in plain text. If the controller offers `Basic256Sha256` / `SignAndEncrypt`, set it in the profile with a client certificate.
5. **Serve**: `server\.venv\Scripts\krc-twin serve`, then open the dashboard.
6. **Calibrate the twin**: jog **one axis at a time** on the pendant and check that the twin moves the same joint the same way. Fix `sign` / `offset_deg` / `limits_deg` in `server/krc_twin/profiles/<robot>.json`, then set `"verified": true`. For a different robot model, copy the profile and change `robot_profile` in the YAML.
7. **Condition monitoring**: set the hard limits (`health.motor_temp_alarm_c` and the others) from the robot's own documentation; the defaults are placeholders, not KUKA values. Let the robot run its normal production, breaks included, for the baseline period (4 h by default) before trusting the Health tab. Don't learn the baseline right after a repair on a part that's still running in.

## API

| Route | |
|---|---|
| `GET /api/health` | 200 when the controller link is live, 503 otherwise (for monitors; no token needed) |
| `GET /api/state` | latest snapshot: joints with status, connection, device info |
| `GET /api/profile` | kinematic profile the twin is built from |
| `GET /api/history?seconds=60` | rolling buffer + per-joint range / peak speed |
| `POST /api/recordings` · `POST /api/recordings/stop` | start / stop recording |
| `GET /api/recordings` · `GET /api/recordings/{id}` | list / fetch (decimated) |
| `GET /api/recordings/{id}/twin.csv` | complete frames only, twin radians, `t` from 0, for simulator replay. Values are sampled on the bridge's clock, not interpolated: differentiate over 0.2 s or more, or smooth first |
| `GET /api/condition` | health per axis and controller, learning progress, what the controller offers, vibration source status |
| `GET /api/condition/signals` · `GET /api/condition/trend?signal=…&hours=24` | long-term trends (min/mean/max per bucket) |
| `GET /api/condition/events?hours=168` | health state changes |
| `POST /api/condition/baseline/reset` | forget the healthy baseline and relearn |
| `GET /api/sim` · `POST /api/sim/wear` · `POST /api/sim/wear/clear` | **demo only** (exist only with the simulator): inject or clear simulated wear |
| `WS /ws/state` | snapshots at `stream.rate_hz` |

## Tests

```powershell
cd server; .venv\Scripts\python -m pytest -q
```

84 tests. The integration tests run against the simulated KR C5 and cover:
- values flow end to end with their status
- exactly one session is held no matter how many snapshots are taken
- a wrong password is reported as an auth error
- an unreachable controller backs off
- a server killed mid-stream is flagged stale and recovers
- a frozen robot is not stale
- a Bad StatusCode is surfaced
- a node-map mismatch gives a clear error
- URI-based namespace resolution beats a wrong fallback index
- the HTTP/WebSocket API, recording and export
- token enforcement
- the read-only guarantee
- 40010 condition signals found by BrowseName at arbitrary IDs, with bool / string / datetime types
- a signal the controller doesn't offer is "not offered", not an error
- a vibration sensor that dies goes stale on its own, without affecting the controller link, and its stale data isn't used
- the detector tests listed under Predictive maintenance
- `test_regressions.py`: one test per way the bridge used to mislead (old values after a reconnect, a dead subscription, clock steps, unknown units, silent sensors "clearing" an alarm, a full disk, other websites, ...)
- forward kinematics against a separate trigonometric calculation, and the KR 16-2's published 1611 mm reach

There is no linter set up for the dashboard; `npm run typecheck` and `npm run build` are the checks.

## Roadmap

- Replay recorded trajectories in Isaac Sim through [isaac-physics-mcp](https://github.com/shakshat27/isaac-physics-mcp), and compare simulated vs real joint tracking.
- Put the twin inside a workcell scanned with [scan2sim](https://github.com/shakshat27/scan2sim).
- More robot profiles (verified on hardware, one per model).
- Condition features from the controller's own trace (motor current, torque) via KUKA's trace export, if the cell allows it.

## Known issues

- A robot profile holds axes and flange only. Tool, base and KUKA's A/B/C angles are not modelled, so the twin shows the flange, not the TCP.
- A page that tricks the browser by DNS rebinding could still *read* the API on localhost when no `KRC_TWIN_API_TOKEN` is set. It can't POST or open the WebSocket.
- With a token, the WebSocket carries it in the URL, so it appears in the bridge's access log.

- `npm audit` reports PostCSS advisories that reach this project through Next.js 15's bundled copy. It only runs at build time on this repo's own CSS; the fix needs Next 16, a major upgrade not done yet.

## Layout

```
server/krc_twin/   bridge.py (OPC UA + discovery), readonly.py (request allow-list), api.py, recorder.py, profile.py, nodemap.py, cli.py,
                   health.py (condition engine), trends.py (SQLite), sim_model.py + fakekrc.py (simulator)
server/config/     controller profiles (node map, timings)
server/tests/      pytest suite (simulated KRC)
components/twin/   dashboard: twin viewer, panels, chart, recordings, health panel
lib/twin.ts        types, API client, live stream hook
docs/              hardware evidence
```

`opc_server.py` at the root is the 2025 prototype, kept only as evidence of the node IDs that worked on hardware. It is replaced by `server/` and should not be run (it reads `OPCUA_URL` / `OPCUA_USER` / `OPCUA_PASSWORD` and opens a new session per request).

MIT licence. KUKA is a trademark of KUKA AG; this project is not affiliated with or endorsed by KUKA.
