# krc-twin

A live 3D twin and health monitor for KUKA robots with a KR C5 controller. It mirrors the robot's joints, records its motion for replay in a simulator, and watches temperature, load and vibration for early signs of wear.

It is **read-only**: it can't move the robot or change the controller.

```
KUKA KR C5 ──OPC UA──► bridge (Python, port 8765) ──► dashboard (Next.js, port 3000)
```

> **Status:** tested only against a simulated controller. Two of the data addresses it uses, joint position and motor temperature, come from a real KUKA cabinet; this version has not been run on one. The 3D model is a KR 16-2 and is not verified against a real robot.

## Start it (no robot needed)

*Already installed? Go to [Start it again later](#start-it-again-later).*

You need Python 3.10 or later and [Node.js](https://nodejs.org) 18.18 or later. Commands are for Windows PowerShell; on macOS or Linux use `.venv/bin/` instead of `.venv\Scripts\`.

**1. Install (once)**

```powershell
git clone https://github.com/shakshat27/Kuka-IOT-DashBoard.git
cd Kuka-IOT-DashBoard
npm install
cd server
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
```

**2. Start the simulated robot and the bridge**, in the `server` folder:

```powershell
.venv\Scripts\krc-twin demo
```

**3. Start the dashboard**, in a second terminal in the main `Kuka-IOT-DashBoard` folder:

```powershell
npm run dev
```

Open <http://localhost:3000>. The robot should be orange and moving, with a green **live** badge. Press Ctrl+C in both terminals to stop.

**4. See it catch wear:**

1. Open the **Health** tab and wait about 9 minutes while it learns what healthy looks like.
2. Under **Simulator controls**, press **Inject** to wear out the A3 gearbox.
3. A3, and only A3, goes to WATCH and then ALARM. **Heal** removes the wear.

**5. Watch a real robot wear out.** Click **Wear replay** at the top, or open <http://localhost:3000/wear>. It replays a real experiment in which a six-axis robot ran until one gearbox wore out, and shows the detector finding the joint. For the same result as a table, run this in the `server` folder:

```powershell
.venv\Scripts\krc-twin wear
```

## Look for wear in your own torque traces

KUKA's OPC UA interface doesn't offer motor torque, so this needs trace files exported from the controller. It has been tested on a simulated KR 16 arm and on the real experiment above, but **not on a KUKA robot**.

1. Save each recording as a CSV with the columns `t` (seconds), `q1` to `q6` (degrees) and `tau1` to `tau6` (motor torque in Nm at the joint), sampled at least every 20 ms. Every joint has to move.
2. Put at least 24 recordings of the healthy robot in one folder, some cold and some warm. Put newer recordings of the same motions in another, named so that they sort by date.
3. In the `server` folder:
   ```powershell
   .venv\Scripts\krc-twin wear-check --profile kr16_2 --healthy C:\traces\healthy --later C:\traces\later
   ```

## Connect a real KR C5

Everything here only reads from the controller. Run the commands in the `server` folder.

1. **Network.** Put the PC on the controller's OPC UA network, and set the controller's address under `endpoint` in `server/config/krc5.yaml`.
2. **Login.** Set it in the terminal, never in a file:
   ```powershell
   $env:KRC_OPCUA_USER = "OpcUaOperator"
   $env:KRC_OPCUA_PASSWORD = "<password>"
   ```
3. **Look before you connect.** This lists what the controller offers:
   ```powershell
   .venv\Scripts\krc-twin probe --out probe.json
   ```
   Copy the robot and device namespace URIs from it into `namespaces` in `krc5.yaml`.
4. **Start the bridge**, then the dashboard as in step 3 above:
   ```powershell
   .venv\Scripts\krc-twin serve
   ```
5. **Check the 3D model.** Jog one axis at a time and check that the twin moves the same way. Correct `sign`, `offset_deg` and `limits_deg` in `server/krc_twin/profiles/`.
6. **Set the alarm limits** from KUKA's documentation. The defaults are placeholders, not KUKA values.
7. **Let it learn** through about 4 hours of normal production before trusting the Health tab.

By default the password crosses the network unencrypted. [docs/details.md](docs/details.md#real-hardware-runbook) covers encryption and the full runbook.

## Start it again later

You need two terminals. Nothing needs installing again.

**Terminal 1**, in the `server` folder (for a real robot, set the login and use `serve` instead of `demo`):

```powershell
.venv\Scripts\krc-twin demo
```

**Terminal 2**, in the main folder:

```powershell
npm run dev
```

Open <http://localhost:3000>. **To stop**, press Ctrl+C in both terminals.

## If it won't start, or something goes wrong

| Problem | Fix |
|---|---|
| `python` is not recognized | install Python from [python.org](https://www.python.org/downloads/) with "Add to PATH" ticked, then open a new terminal |
| "The system cannot find the path" or `.venv\Scripts\...` is not recognized | you are in the wrong folder, or step 1 (install) hasn't been done there |
| `npm` "cannot be loaded because running scripts is disabled" | type `npm.cmd` instead of `npm` |
| `npm` is not recognized | install [Node.js](https://nodejs.org), then open a new terminal |
| "The dashboard cannot reach the bridge" | start `krc-twin demo` or `krc-twin serve` |
| The robot is grey | the data is not live; this is the last known position |
| Port 3000 is in use | stop the other app. On another port the bridge refuses the page unless you list its address in `KRC_TWIN_CORS` |
| Port 8765, 4840 or 4841 is in use | another demo is still running; stop it |
| The login is rejected | check `KRC_OPCUA_USER` and `KRC_OPCUA_PASSWORD` in the same terminal |
| An axis shows PARTIAL or UNKNOWN | it is still learning, or the robot runs at a speed it hasn't learned. After a program change, press **Relearn baseline** |
| No vibration data from a real robot | the KR C5 doesn't provide any; it needs added sensors |

## Commands

Put `.venv\Scripts\` in front of `krc-twin` commands and run it in the `server` folder, for example `.venv\Scripts\krc-twin demo`. The same goes for the fixes above.

| Command | What it does |
|---|---|
| `krc-twin demo` | simulated robot and bridge together (`--fresh` forgets what it learned) |
| `krc-twin serve` | bridge to a real controller |
| `krc-twin probe` | list what a controller offers |
| `krc-twin fakekrc --chaos` | simulated controller only, dropping out every 20 s |
| `npm run dev` | dashboard |
| `npm run build`, then `npm start` | production dashboard |

## Settings

The controller profile is `server/config/krc5.yaml`. These are environment variables:

| Variable | |
|---|---|
| `KRC_OPCUA_USER`, `KRC_OPCUA_PASSWORD` | controller login |
| `KRC_ENDPOINT` | controller address, instead of the one in the profile |
| `KRC_TWIN_CONFIG` | path to another profile |
| `KRC_TWIN_API_TOKEN` | required before the bridge will listen beyond this computer |
| `KRC_TWIN_CORS` | dashboard addresses the bridge accepts (default: port 3000 on this computer) |
| `NEXT_PUBLIC_TWIN_API`, `NEXT_PUBLIC_TWIN_TOKEN` | for the dashboard: bridge address and token, if the bridge is on another computer |

## Tests

In the `server` folder:

```powershell
.venv\Scripts\python -m pytest -q
```

92 tests, run against the simulated controller (about 2 minutes). For the dashboard, run `npm run typecheck` in the main folder.

## Good to know

- **It gives early warnings, not a remaining-life estimate.** It tells you an axis now behaves differently from when it was healthy.
- **The Health tab has only seen simulated faults.** The separate torque method behind **Wear replay** was tested on a real gearbox failure: it found the worn joint in all 7 motions it could judge and hadn't been tuned on, but late (850 to 1,280 of about 55,000 cycles before the end) and with a false alarm in 3 of them. That robot is a Mitsubishi, not a KUKA.
- **`opc_server.py` is the old 2025 prototype.** Don't run it.

How the monitoring works, the full runbook, the API and known issues: [docs/details.md](docs/details.md).

What changed recently: [CHANGELOG.md](CHANGELOG.md).

MIT licence, except the wear experiment data in `server/krc_twin/data`, which is CC BY-SA 4.0 ([details](server/krc_twin/data/README.md)). KUKA is a trademark of KUKA AG; this project is not affiliated with or endorsed by KUKA.
