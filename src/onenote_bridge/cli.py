"""Command line entry point for local operation and MCP clients."""
import argparse
import json
import sys

from .core import Bridge
from .storage.audit import RESOLUTIONS


def command_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onenote-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve")
    commands.add_parser("doctor")
    commands.add_parser("operation-status", help="Read journal state only").add_argument("operation_id")
    security = commands.add_parser("security", help="Inspect or maintain offline storage permissions")
    actions = security.add_subparsers(dest="action", required=True)
    actions.add_parser("audit-acl")
    repair_parser = actions.add_parser("repair-acl")
    repair_parser.add_argument("--backup-id", help="Require the inventory and descriptors in this ACL snapshot")
    repair = repair_parser.add_mutually_exclusive_group(required=True)
    repair.add_argument("--dry-run", action="store_true")
    repair.add_argument("--apply", action="store_true", help="Back up and repair offline ACLs")
    restore = actions.add_parser("restore-acl")
    restore.add_argument("--backup-id", required=True)
    restore.add_argument("--apply", action="store_true", required=True)
    maintenance = commands.add_parser("maintenance").add_subparsers(dest="category", required=True)
    reviews = maintenance.add_parser("unresolved").add_subparsers(dest="action", required=True)
    reviews.add_parser("list")
    reviews.add_parser("show").add_argument("record_id")
    resolve = reviews.add_parser("resolve")
    resolve.add_argument("record_id")
    resolve.add_argument("--outcome", required=True, choices=RESOLUTIONS)
    resolve.add_argument("--reason", required=True)
    resolve.add_argument("--confirm", action="store_true", required=True)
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
    create.add_argument("--title", help="Suggested title for manual naming in OneNote")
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
    core = None
    try:
        if args.command == "security":
            result = Bridge.storage_permissions(args.action, apply=getattr(args, "apply", False),
                                                backup_id=getattr(args, "backup_id", None))
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return 0
        if args.command == "operation-status":
            print(json.dumps(Bridge.local_operation_status(args.operation_id), ensure_ascii=True))
            return 0
        if args.command == "serve":
            from .server import serve
            serve()
            return 0
        core = Bridge()
        if args.command == "maintenance":
            if args.action == "list":
                result = core.unresolved_operations()
            elif args.action == "show":
                result = core.inspect_operation(args.record_id)
            else:
                print(json.dumps(core.inspect_operation(args.record_id), ensure_ascii=True), file=sys.stderr)
                result = core.resolve_operation(args.record_id, args.outcome, args.reason, confirm=args.confirm)
        elif args.command == "doctor":
            result = core.health()
        elif args.command == "index":
            if args.action == "status":
                result = core.index_status()
            else:
                result = core.refresh_index(args.action == "rebuild")
        elif args.command == "read-page":
            result = core.read(args.page_id, args.format, args.offset, args.max_chars)
        elif args.command == "search":
            result = core.search(args.query, args.limit, args.section_id, args.notebook_id)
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
        return int(result.get("onenote_connected") is False
                   or result.get("state") in {"pending", "executing"}
                   or result.get("content_status") in {"not_written", "unknown"})
    except Exception as exc:  # noqa: BLE001 - CLI errors go to stderr and a nonzero exit status
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if core:
            core.dispatcher.close()
