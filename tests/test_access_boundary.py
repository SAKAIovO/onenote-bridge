"""Regression checks at the public CLI and MCP entry points."""
import asyncio
import json
import sys
from unittest.mock import Mock

from onenote_bridge import cli
from onenote_bridge.core import Bridge
from onenote_bridge.server import make_server


def test_maintenance_preview_never_starts_bridge_or_opens_sqlite(tmp_path, monkeypatch, capsys):
    def unexpected(*args):
        raise AssertionError("Metadata commands must not initialize Bridge")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(Bridge, "__init__", unexpected)

    def call(*args):
        monkeypatch.setattr(sys, "argv", ["onenote-bridge", "security", *args])
        assert cli.main() == 0
        return json.loads(capsys.readouterr().out)

    assert call("audit-acl")["status"] == "absent"
    assert not list(tmp_path.iterdir())
    root = tmp_path / "OneNoteBridge"
    root.mkdir()
    db = root / "index.sqlite3"
    db.write_bytes(b"synthetic, deliberately not a database")
    before = call("audit-acl")
    plan = call("repair-acl", "--dry-run")
    assert plan["objects"] == before["objects"] == call("audit-acl")["objects"]
    assert plan["directory"] == str(root) and plan["apply"] is False
    assert db.read_bytes() == b"synthetic, deliberately not a database"
    assert list(root.iterdir()) == [db] and list(tmp_path.iterdir()) == [root]


def test_mcp_and_cli_dispatch_index_calls_to_core(monkeypatch, capsys):
    # A client adapter can serve these requests without a storage object or DB path.
    core = Mock(spec=["search", "refresh_index", "dispatcher"])
    core.search.return_value = {"results": []}
    core.refresh_index.return_value = {"updated": 0}
    monkeypatch.setattr(cli, "Bridge", lambda: core)
    server = make_server(core)
    for name, args, argv in [
            ("search_pages", {"query": "synthetic"}, ["search", "synthetic"]),
            ("refresh_index", {"rebuild": True}, ["index", "rebuild"])]:
        reply = asyncio.run(server.call_tool(name, args))
        monkeypatch.setattr(sys, "argv", ["onenote-bridge", *argv])
        assert cli.main() == 0
        assert json.loads(reply.content[0].text) == json.loads(capsys.readouterr().out)
    for method in (core.search, core.refresh_index):
        assert method.call_count == 2 and method.call_args_list[0] == method.call_args_list[1]
    tools = {t.name for t in asyncio.run(server.list_tools())}
    assert tools == {"health_check", "list_notebooks", "list_sections", "list_pages", "read_page",
                     "get_page_link", "search_pages", "find_related_pages", "index_status",
                     "refresh_index", "create_page", "append_page", "get_operation_status"}
