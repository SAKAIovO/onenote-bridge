"""Command line entry point for local operation and MCP clients."""
import argparse
import json
import sys

from .core import Bridge
from .search.engine import search
from .storage.sync import refresh


def command_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onenote-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("doctor")
    commands.add_parser("index").add_argument("action", choices=["status", "refresh", "rebuild"])
    read = commands.add_parser("read-page")
    read.add_argument("page_id")
    read.add_argument("--format", choices=["markdown", "structured"], default="markdown")
    read.add_argument("--offset", type=int, default=0)
    read.add_argument("--max-chars", type=int, default=10000)
    lookup = commands.add_parser("search")
    lookup.add_argument("query")
    lookup.add_argument("--limit", type=int, default=20)
    lookup.add_argument("--notebook-id")
    lookup.add_argument("--section-id")
    create = commands.add_parser("create-page")
    create.add_argument("--section-id", required=True)
    create.add_argument("--notebook-id")
    create.add_argument("--title", required=True)
    append = commands.add_parser("append-page")
    append.add_argument("--page-id", required=True)
    for op in (create, append):
        source = op.add_mutually_exclusive_group(required=True)
        source.add_argument("--body", help="Plain text to add")
        source.add_argument("--body-stdin", action="store_true", help="Read plain text from stdin")
        mode = op.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
        mode.add_argument("--confirm", action="store_true", help="Submit the approved preview")
        op.add_argument("--preview-id", help="ID returned by the dry run")
    return parser


def main() -> int:
    args = command_parser().parse_args()
    core = Bridge()
    try:
        if args.command == "serve":
            from .server import make_server
            make_server(core).run(transport="stdio")
            return 0
        if args.command == "doctor":
            result = core.health()
        elif args.command == "index":
            if args.action == "status":
                result = core.store.status()
            else:
                result = refresh(core.store, core.dispatcher, args.action == "rebuild")
        elif args.command == "read-page":
            if args.offset < 0 or not 1 <= args.max_chars <= 50000:
                raise ValueError("Use a nonnegative offset and 1 to 50000 characters.")
            result = core.read(args.page_id, args.format, args.offset, args.max_chars)
        elif args.command == "search":
            if not 1 <= args.limit <= 100 or len(args.query) > 512:
                raise ValueError("Use a query of up to 512 characters and a limit of 1 to 100.")
            result = search(core.store, args.query, args.limit, args.section_id, args.notebook_id)
        else:
            if args.body_stdin and not sys.stdin.isatty():
                sys.stdin.reconfigure(encoding="utf-8-sig")
            body = sys.stdin.read(50001) if args.body_stdin else args.body
            mode = {"dry_run": not args.confirm, "confirm": args.confirm, "preview_id": args.preview_id}
            if args.command == "create-page":
                result = core.writes.create_page(args.section_id, args.title, body,
                                                 notebook_id=args.notebook_id, **mode)
            else:
                result = core.writes.append_page(args.page_id, body, **mode)
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(result.get("onenote_connected") is False)
    except Exception as exc:  # noqa: BLE001 - CLI errors go to stderr and a nonzero exit status
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        core.dispatcher.close()
