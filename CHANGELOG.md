# Changelog

## Unreleased: finds a worn joint in a real robot's data (24 December 2026)

**Look at this first**: start the demo and the dashboard, then open <http://localhost:3000/wear>. It replays a real robot running until one gearbox wore out. Or run `krc-twin wear` in the `server` folder for the same result as a table.

**New**
- A torque model of the whole arm, learned from ordinary motion of the healthy robot. It works out how much extra friction each joint has, and removes what warm grease does to all joints at once.
- **Wear replay** page and `krc-twin wear` command, on a real experiment (ME-AD, CC BY-SA 4.0).
- `krc-twin wear-check` looks for a worn joint in your own torque traces.
- README reorganised so that starting comes first; design notes moved to `docs/details.md`.

**Results**: settings chosen on one motion, frozen, then run on motions they had never seen
- Worn joint found in 7 of 7 unseen motions, including four at twice the speed.
- The alarm comes 850 to 1,280 cycles before the end, out of about 55,000.
- A false alarm on another joint in 3 of the 7.

**How it was tested**
- 92 tests pass, plus the type check and the production build. One test wears a joint of a simulated KR 16 while its grease warms up; only that joint alarms.
- All 28,824 downloaded recordings passed their checksums.

**What didn't work, and what this doesn't show**
- 8 more motions couldn't be judged, because joint 4 stands still in them.
- It is one robot and one failure, not seven independent tests, and the warning comes late in its life.
- That robot is a Mitsubishi. Nothing here has run on a KUKA, and KUKA's OPC UA interface doesn't offer motor torque, so a KR C5 would need exported trace files.
- The Health tab still uses its older method, tested only on simulated faults.

**Fixed**: a test that could fail on a busy PC.
