"""Command line entry point for local operation and MCP clients."""
import argparse
import json
import sys

from .core import Bridge
from .storage.sync import refresh


def main() -> int:
    parser = argparse.ArgumentParser(prog="onenote-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("doctor")
    commands.add_parser("index").add_argument("action", choices=["status", "refresh", "rebuild"])
    args = parser.parse_args()
    core = Bridge()
    try:
        if args.command == "serve":
            from .server import make_server
            make_server(core).run(transport="stdio")
            return 0
        if args.command == "doctor":
            result = core.health()
        elif args.action == "status":
            result = core.store.status()
        else:
            result = refresh(core.store, core.dispatcher, args.action == "rebuild")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(result.get("onenote_connected") is False)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        core.dispatcher.close()
