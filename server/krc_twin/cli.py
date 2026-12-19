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


def _demo(args: argparse.Namespace) -> None:
    """Simulated controller + API in one process, wired together."""
    import uvicorn

    from .api import create_app, with_simulator
    from .config import load_settings
    from .fakekrc import FakeKrc

    os.environ.setdefault("KRC_OPCUA_USER", "OpcUaOperator")
    os.environ.setdefault("KRC_OPCUA_PASSWORD", "kuka")
    settings = load_settings(args.config)
    sim = FakeKrc(port=args.opc_port, username=os.environ["KRC_OPCUA_USER"],
                  password=os.environ["KRC_OPCUA_PASSWORD"])
    settings.controller.endpoint = sim.endpoint
    app = with_simulator(create_app(settings), sim)
    print(f"demo: simulated KRC on {sim.endpoint}, API on http://127.0.0.1:{args.port}")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level=args.log_level)


async def _probe_async(args: argparse.Namespace) -> dict:
    """Read-only survey of a controller: namespace array and the address space below Objects."""
    from asyncua import Client, ua

    from .config import load_settings

    settings = load_settings(args.config)
    c = settings.controller
    client = Client(args.endpoint or c.endpoint, timeout=c.connect_timeout_s)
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
    d.set_defaults(fn=_demo)

    pr = sub.add_parser("probe", help="read-only survey of a controller's address space")
    pr.add_argument("--config")
    pr.add_argument("--endpoint")
    pr.add_argument("--depth", type=int, default=6)
    pr.add_argument("--max-nodes", type=int, default=5000)
    pr.add_argument("--out", help="write JSON here instead of stdout")
    pr.set_defaults(fn=_probe)

    args = p.parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args.fn(args)


if __name__ == "__main__":
    main()
