# krc-twin

A **read-only digital twin for KUKA KRC controllers**: it mirrors a real robot's joints into a live 3D twin, records real motion, and exports it in a form a simulator can replay. This is the "real → sim" half of real2sim.

```
 KUKA KRC (OPC UA option)                 krc-twin bridge (Python)                    dashboard (Next.js)
 ┌─────────────────────┐  one session,    ┌──────────────────────────────┐  WebSocket  ┌──────────────────────┐
 │ A1..A6 ActualPosition├─ subscription ─►│ status codes kept per value  ├────────────►│ 3D twin (three.js)   │
 │ motor temperatures   │   + heartbeat   │ liveness / stale detection   │  20 Hz      │ axes + limits        │
 │ device info          │                 │ reconnect w/ backoff         │             │ live trends          │
 └─────────────────────┘   READ ONLY      │ recorder → CSV / twin export │◄── REST ────┤ record / replay      │
                                          └──────────────────────────────┘             └──────────────────────┘
```

## Validation status (read this first)

- The node IDs come from a **real KRC** (June 2025, see [docs/observed_nodes.md](docs/observed_nodes.md)).
- Everything since has been tested against a **simulated KRC** that serves exactly those node IDs at the same namespace indices, behind username auth. It has **not** been re-verified on a controller.
- The twin geometry (KR 6 R900 sixx) is marked **unverified**: link lengths, axis directions and limits come from public specs as recalled. The dashboard says so on screen until the profile's `verified` flag is set.
- No performance numbers are claimed beyond the test suite below.

## Hardening: what changed from the 2025 prototype

| Prototype (`opc_server.py` + v0 dashboard) | krc-twin |
|---|---|
| New OPC UA session for **every HTTP poll** (every 2 s, per browser tab): exhausts controller session slots | One persistent session per bridge, data through a subscription |
| Errors turned into `None` or hidden | Every value carries its OPC UA StatusCode; Bad values are shown as Bad and the twin holds the last good pose |
| No idea whether data was fresh | Heartbeat liveness; values flagged stale when the link goes quiet. A robot standing still is **not** stale (tested) |
| Crash or hang on network loss | Reconnect with exponential backoff and jitter; namespaces re-resolved after each reconnect |
| Endpoint and password hardcoded in source | YAML profile + credentials only from environment variables |
| Namespace indices hardcoded | Looked up by URI when known, observed index as fallback, resolution shown in the UI |
| Units assumed | `EngineeringUnits` read from the server; radians converted; "unit assumed" shown when the server gives none |
| Fake stats, fake charts, `alert()` buttons | Nothing on screen is invented |
| — | Strictly read-only: no write or method-call code path exists; a test fails the build if one appears |
| — | API binds to localhost; refuses non-local binding without `KRC_TWIN_API_TOKEN`; path-traversal-safe recording IDs |

## Quick start (no robot needed)

```powershell
cd server
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\krc-twin demo            # simulated KRC on :4840 + API on :8765
```

```powershell
npm install
npm run dev                             # dashboard on http://localhost:3000
```

`krc-twin fakekrc --chaos` runs the simulator alone and drops it for 5 s every 20 s, to watch the bridge recover.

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
   Copy the namespace **URIs** for the robot and device namespaces into `server/config/krc4-observed.yaml` (`namespaces.*.uri`), so a renumbering can't silently point you at the wrong nodes.
4. **Security**: the default is `security: None`, which sends the password in plain text. If the controller offers `Basic256Sha256` / `SignAndEncrypt`, set it in the profile with a client certificate.
5. **Serve**: `server\.venv\Scripts\krc-twin serve`, then open the dashboard.
6. **Calibrate the twin**: jog **one axis at a time** on the pendant and check that the twin moves the same joint the same way. Fix `sign` / `offset_deg` / `limits_deg` in `server/krc_twin/profiles/<robot>.json`, then set `"verified": true`. For a different robot model, copy the profile and change `robot_profile` in the YAML.

## API

| Route | |
|---|---|
| `GET /api/health` | 200 when the controller link is live, 503 otherwise (for monitors; no token needed) |
| `GET /api/state` | latest snapshot: joints with status, connection, device info |
| `GET /api/profile` | kinematic profile the twin is built from |
| `GET /api/history?seconds=60` | rolling buffer + per-joint range / peak speed |
| `POST /api/recordings` · `POST /api/recordings/stop` | start / stop recording |
| `GET /api/recordings` · `GET /api/recordings/{id}` | list / fetch (decimated) |
| `GET /api/recordings/{id}/twin.csv` | complete frames only, twin radians, `t` from 0, for simulator replay |
| `WS /ws/state` | snapshots at `stream.rate_hz` |

## Tests

```powershell
cd server; .venv\Scripts\python -m pytest -q
```

30 tests. The integration tests run against the simulated KRC and cover:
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

## Roadmap

- Replay recorded trajectories in Isaac Sim through [isaac-physics-mcp](https://github.com/shakshat27/isaac-physics-mcp), and compare simulated vs real joint tracking.
- Put the twin inside a workcell scanned with [scan2sim](https://github.com/shakshat27/scan2sim).
- More robot profiles (verified on hardware, one per model).

## Known issues

- `npm audit` reports PostCSS advisories that reach this project through Next.js 15's bundled copy. It only runs at build time on this repo's own CSS; the fix needs Next 16, a major upgrade not done yet.

## Layout

```
server/krc_twin/   bridge.py (OPC UA), api.py, recorder.py, profile.py, nodemap.py, fakekrc.py, cli.py
server/config/     controller profiles (node map, timings)
server/tests/      pytest suite (simulated KRC)
components/twin/   dashboard: twin viewer, panels, chart, recordings
lib/twin.ts        types, API client, live stream hook
docs/              hardware evidence
```

`opc_server.py` at the root is the 2025 prototype, kept only as evidence of the node IDs that worked on hardware. It is replaced by `server/` and should not be run (it reads `OPCUA_URL` / `OPCUA_USER` / `OPCUA_PASSWORD` and opens a new session per request).

MIT licence. KUKA is a trademark of KUKA AG; this project is not affiliated with or endorsed by KUKA.
