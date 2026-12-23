"""Command line: serve | fakekrc | demo | probe."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys


def _serve(args: argparse.Namespace) -> None:
    import uvicorn

    from .api import create_app
    from .config import load_settings

    settings = load_settings(args.config)
    if args.endpoint:
        settings.controller.endpoint = args.endpoint
    if args.host not in ("127.0.0.1", "localhost", "::1") and not os.environ.get("KRC_TWIN_API_TOKEN"):
        print("refusing to bind to a non-local address without KRC_TWIN_API_TOKEN set", file=sys.stderr)
        sys.exit(2)
    uvicorn.run(create_app(settings), host=args.host, port=args.port, log_level=args.log_level)


def _fakekrc(args: argparse.Namespace) -> None:
    from .fakekrc import serve_forever

    asyncio.run(serve_forever(args.host, args.port, args.user, args.password, chaos=args.chaos))


def demo_settings(config: str | None, opc_port: int, vib_port: int):
    """Settings for the all-simulated demo: simulated vibration sensors and fast health windows."""
    from .config import ExternalSignal, ExternalSource, NamespaceRef, load_settings
    from .fakekrc import VIB_NS_URI
    from .sim_model import VIBRATION_AXES

    settings = load_settings(config)
    settings.controller.endpoint = f"opc.tcp://127.0.0.1:{opc_port}"
    signals = {}
    for a in VIBRATION_AXES:
        signals[f"A{a}.v_rms"] = ExternalSignal(node=f"{{vib}};s=A{a}Gearbox.v_rms", unit="mm/s", joint=f"A{a}")
        signals[f"A{a}.a_peak"] = ExternalSignal(node=f"{{vib}};s=A{a}Gearbox.a_peak", unit="g", joint=f"A{a}")
        signals[f"A{a}.kurtosis"] = ExternalSignal(node=f"{{vib}};s=A{a}Gearbox.kurtosis", joint=f"A{a}")
    settings.external_sources = [ExternalSource(
        name="vibration", endpoint=f"opc.tcp://127.0.0.1:{vib_port}", simulated=True,
        namespaces={"vib": NamespaceRef(uri=VIB_NS_URI, fallback_index=2)}, signals=signals)]
    # compressed time scales so a demo shows learning -> healthy -> wear within minutes
    h = settings.health
    h.window_s, h.baseline_windows, h.thermal_tau_s, h.trend_bucket_s = 10, 30, 100, 5
    h.db = h.db.with_name("demo-condition.sqlite")
    return settings


def _demo(args: argparse.Namespace) -> None:
    """Simulated controller + simulated vibration sensors + API in one process."""
    import uvicorn

    from .api import create_app, with_simulator
    from .fakekrc import FakeKrc, FakeVibrationSensor, SimRig

    os.environ.setdefault("KRC_OPCUA_USER", "OpcUaOperator")
    os.environ.setdefault("KRC_OPCUA_PASSWORD", "kuka")
    settings = demo_settings(args.config, args.opc_port, args.vib_port)
    if args.fresh and settings.health.db.exists():
        settings.health.db.unlink()
    krc = FakeKrc(port=args.opc_port, username=os.environ["KRC_OPCUA_USER"],
                  password=os.environ["KRC_OPCUA_PASSWORD"])
    rig = SimRig(krc, FakeVibrationSensor(krc.model, port=args.vib_port))
    app = with_simulator(create_app(settings), rig)
    print(f"demo: simulated KRC on {krc.endpoint}, simulated vibration sensors on port {args.vib_port}, "
          f"API on http://127.0.0.1:{args.port}")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level=args.log_level)


async def _probe_async(args: argparse.Namespace) -> dict:
    """Read-only survey of a controller: namespace array and the address space below Objects."""
    from asyncua import ua

    from .config import load_settings
    from .readonly import ReadOnlyClient

    settings = load_settings(args.config)
    c = settings.controller
    client = ReadOnlyClient(args.endpoint or c.endpoint, timeout=c.connect_timeout_s)
    if c.username:
        client.set_user(c.username)
    if c.password:
        client.set_password(c.password)
    if c.security and c.security != "None":
        await client.set_security_string(c.security)
    out: dict = {}
    async with client:
        out["endpoint"] = args.endpoint or c.endpoint
        out["namespaces"] = await client.get_namespace_array()
        seen = 0

        async def walk(node, depth: int) -> dict:  # noqa: ANN001
            nonlocal seen
            seen += 1
            item = {"node_id": node.nodeid.to_string(),
                    "browse_name": (await node.read_browse_name()).to_string(),
                    "class": (await node.read_node_class()).name}
            if item["class"] == "Variable":
                try:
                    dv = await node.read_data_value()
                    item["value"] = str(dv.Value.Value)[:120]
                    item["status"] = dv.StatusCode.name
                except Exception as e:  # noqa: BLE001
                    item["status"] = type(e).__name__
            if depth < args.depth and seen < args.max_nodes:
                kids = await node.get_children(refs=ua.ObjectIds.HierarchicalReferences)
                item["children"] = [await walk(k, depth + 1) for k in kids if seen < args.max_nodes]
            return item

        out["objects"] = await walk(client.nodes.objects, 0)
        out["nodes_visited"] = seen
    return out


def _probe(args: argparse.Namespace) -> None:
    result = asyncio.run(_probe_async(args))
    text = json.dumps(result, indent=2)
    if args.out:
        from pathlib import Path

        Path(args.out).write_text(text, encoding="utf-8")
        print(f"wrote {args.out} ({result['nodes_visited']} nodes)")
        print("namespaces:")
        for i, ns in enumerate(result["namespaces"]):
            print(f"  ns={i}: {ns}")
    else:
        print(text)


def _wear(_args: argparse.Namespace) -> None:
    from .wear import summary

    s = summary()
    print(f"{s['robot']}; joint {s['damaged_joint']} was the one that wore out")
    print(f"{'operation':<16}{'recordings':>11}{'J' + str(s['damaged_joint']) + ' alarm at cycle':>19}{'last cycle':>12}   false alarms")
    for o in s["operations"]:
        alarm = o["alarm"][s["damaged_joint"] - 1]
        print(f"{o['id'] + ('' if o['unseen'] else ' (design)'):<16}{o['recordings']:>11}{alarm if alarm is not None else 'none':>19}"
              f"{o['last_cycle']:>12}   {', '.join(f'J{j}' for j in o['false_alarms']) or '-'}")
    unseen = [o for o in s["operations"] if o["unseen"]]
    print(f"\nunseen operations: worn joint found in {sum(o['found'] for o in unseen)} of {len(unseen)}, "
          f"false alarms in {sum(bool(o['false_alarms']) for o in unseen)}")
    print(f"{s['not_judged']} more operations couldn't be judged: they are partial motions in which joint 4 stands still")
    print(f"Data: {s['source']}, {s['license']}")


def _wear_check(args: argparse.Namespace) -> None:
    from pathlib import Path

    from .profile import ProfileError, load_profile
    from .wear import TraceError, check

    try:
        r = check(load_profile(args.profile), Path(args.healthy), Path(args.later))
    except (TraceError, ProfileError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    for j in r["joints"]:
        state = f"ALARM since {j['alarm_at']}" if j["alarm_at"] else "ok"
        print(f"{j['joint']}: friction {j['rise_nm']:+.2f} Nm against healthy, limit {j['limit_nm']:.2f} Nm  {state}")
    if r["in_a_row"] < 8:
        print(f"note: only {r['recordings']} later recordings, so an alarm needs just {r['in_a_row']} in a row")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="krc-twin", description=__doc__)
    p.add_argument("--log-level", default="info")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="bridge a real controller and serve the API")
    s.add_argument("--config")
    s.add_argument("--endpoint", help="override controller endpoint")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=_serve)

    f = sub.add_parser("fakekrc", help="run the simulated KRC OPC UA server")
    f.add_argument("--host", default="127.0.0.1")
    f.add_argument("--port", type=int, default=4840)
    f.add_argument("--user", default="OpcUaOperator")
    f.add_argument("--password", default="kuka")
    f.add_argument("--chaos", action="store_true", help="drop the server for 5 s every 20 s")
    f.set_defaults(fn=_fakekrc)

    d = sub.add_parser("demo", help="simulated KRC + API in one process")
    d.add_argument("--config")
    d.add_argument("--port", type=int, default=8765)
    d.add_argument("--opc-port", type=int, default=4840)
    d.add_argument("--vib-port", type=int, default=4841)
    d.add_argument("--fresh", action="store_true", help="forget the demo's learned baseline and trends")
    d.set_defaults(fn=_demo)

    pr = sub.add_parser("probe", help="read-only survey of a controller's address space")
    pr.add_argument("--config")
    pr.add_argument("--endpoint")
    pr.add_argument("--depth", type=int, default=6)
    pr.add_argument("--max-nodes", type=int, default=5000)
    pr.add_argument("--out", help="write JSON here instead of stdout")
    pr.set_defaults(fn=_probe)

    w = sub.add_parser("wear", help="find the worn joint in a real robot's wear experiment (no robot needed)")
    w.set_defaults(fn=_wear)

    wc = sub.add_parser("wear-check", help="look for a worn joint in your own torque traces (CSV)")
    wc.add_argument("--profile", default="kr16_2", help="robot profile, for the arm's geometry")
    wc.add_argument("--healthy", required=True, help="folder of CSV traces from the healthy robot")
    wc.add_argument("--later", required=True, help="folder of newer CSV traces of the same motions")
    wc.set_defaults(fn=_wear_check)

    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.log_level.lower() != "debug":   # asyncua logs every publish at info: gigabytes on a bridge left running
        logging.getLogger("asyncua").setLevel(logging.WARNING)
    args.fn(args)


if __name__ == "__main__":
    main()
