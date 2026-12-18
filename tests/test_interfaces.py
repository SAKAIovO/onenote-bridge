import asyncio
import json
import sys
from unittest.mock import Mock
from xml.etree.ElementTree import ParseError

import pytest
from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError

from onenote_bridge import cli
from onenote_bridge.com.client import OneNoteError
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.core import Bridge
from onenote_bridge.parser.onenote_xml import markdown, parse_page
from onenote_bridge.search.engine import search
from onenote_bridge.server import make_server
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.sync import refresh


def test_parser_and_paginated_read(bridge, app):
    page = parse_page(app.page("P"))
    assert page["title"] == "合成页面"
    assert "[source](https://example.org/)" in markdown(page)
    assert "- 进度" in markdown(page) and "[image: 示例]" in markdown(page)
    first = bridge.read("P", "structured", 0, 9)
    tail = bridge.read("P", "structured", first["next_offset"], 5000)
    assert json.loads(first["content"] + tail["content"]) == page
    assert first["truncated"] and tail["next_offset"] is None


def test_each_read_releases_its_onenote_connection(bridge, app, monkeypatch):
    failed, retry = Mock(wraps=app), Mock(wraps=app)
    failed.page.side_effect = OneNoteError("GetPageContent", 0x80042005)
    monkeypatch.setattr(bridge.dispatcher, "factory", Mock(side_effect=[failed, retry]))

    with pytest.raises(OneNoteError):
        bridge.read("P", "markdown", 0, 5000)
    failed.close.assert_called_once_with()

    assert bridge.read("P", "markdown", 0, 5000)["page_id"] == "P"
    retry.close.assert_called_once_with()


@pytest.mark.parametrize("fts", [True, False], ids=["fts", "substring"])
def test_index_search_incremental_and_atomic_refresh(bridge, app, fts, monkeypatch):
    store = Database(bridge.store.path, enable_fts=fts)
    if fts:
        assert store.fts, "The CI interpreter must provide FTS5"
    assert refresh(store, bridge.dispatcher)["updated"] == 1
    assert refresh(store, bridge.dispatcher)["skipped"] == 1
    assert search(store, "研究", notebook_id="B", dispatcher=bridge.dispatcher)["results"][0]["page_id"] == "P"
    assert not search(store, "研究", section_id="other", dispatcher=bridge.dispatcher)["results"]
    assert not search(store, "%_", dispatcher=bridge.dispatcher)["results"]
    if fts:
        assert search(store, "source 研究", dispatcher=bridge.dispatcher)["results"]
    monkeypatch.setattr(app, "page", lambda pid: "<malformed")
    with pytest.raises(ParseError):
        refresh(store, bridge.dispatcher, rebuild=True)
    assert store.status()["status"] == "failed"
    assert search(store, "研究", dispatcher=bridge.dispatcher)["results"][0]["page_id"] == "P"
    app.pages.clear()
    assert refresh(store, bridge.dispatcher)["page_count"] == 0


def test_cli_reads_and_shared_write_flow(bridge, app, monkeypatch, capsys):
    monkeypatch.setattr(cli, "Bridge", lambda: Bridge(bridge.store, Dispatcher(factory=lambda: app)))
    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["onenote-bridge", *args])
        code = cli.main()
        capture = capsys.readouterr()
        return (code, json.loads(capture.out) if code == 0 else capture.err)

    assert invoke("doctor")[1]["write_enabled"] is False
    assert invoke("index", "refresh")[1]["updated"] == 1
    assert invoke("index", "status")[1]["page_count"] == 1
    assert invoke("search", "研究")[1]["results"][0]["page_id"] == "P"
    assert "进度" in invoke("read-page", "P")[1]["content"]
    args = ("append-page", "--page-id", "P", "--body", "a note")
    preview = invoke(*args, "--dry-run")[1]
    assert invoke(*args, "--confirm", "--preview-id", preview["preview_id"])[0] == 1
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    assert invoke(*args, "--confirm", "--preview-id", preview["preview_id"])[1]["verified"]
    create = ("create-page", "--section-id", "S", "--title", "Title", "--body", "Text")
    token = invoke(*create)[1]["preview_id"]
    assert invoke(*create, "--confirm", "--preview-id", token)[1]["page_id"] == "NEW-1"


def test_refresh_picks_up_append_despite_unchanged_office_timestamp(bridge, enabled, app):
    refresh(bridge.store, bridge.dispatcher)
    preview = enabled.append_page("P", "New material")
    result = enabled.append_page("P", "New material", dry_run=False, confirm=True,
                                 preview_id=preview["preview_id"])
    app.pages["P"] = app.pages["P"].replace(result["last_modified"], preview["last_modified"])
    assert refresh(bridge.store, bridge.dispatcher)["updated"] == 1
    assert search(bridge.store, "New material", dispatcher=bridge.dispatcher)["results"][0]["page_id"] == "P"
    assert refresh(bridge.store, bridge.dispatcher)["updated"] == 0


def test_mcp_registered_tools_and_dispatch(bridge, enabled):
    server = make_server(bridge)
    def call(name, **args):
        reply = asyncio.run(server.call_tool(name, args))
        assert not reply.is_error
        return json.loads(reply.content[0].text)

    assert len(asyncio.run(server.list_tools())) == 13
    assert call("get_operation_status", operation_id="absent")["state"] == "not_registered"
    assert call("health_check")["onenote_connected"]
    assert call("list_notebooks")["items"][0]["notebook_id"] == "B"
    assert len(call("list_sections", notebook_id="B")["items"]) == 2
    assert call("list_pages", section_id="S")["items"][0]["page_id"] == "P"
    assert "合成" in call("read_page", page_id="P")["content"]
    assert call("get_page_link", page_id="P")["page_link"].startswith("onenote:")
    assert call("refresh_index")["updated"] == 1
    assert call("index_status")["page_count"] == 1
    assert call("search_pages", query="研究")["results"]
    assert call("find_related_pages", page_id="P")["results"] == []
    create = {"section_id": "S", "title": "Heading", "body": "Sample"}
    token = call("create_page", **create)["preview_id"]
    pid = call("create_page", **create, preview_id=token, confirm=True, dry_run=False)["page_id"]
    preview = call("append_page", page_id=pid, body="Extra")
    assert call("append_page", page_id=pid, body="Extra", preview_id=preview["preview_id"],
                confirm=True, dry_run=False)["verified"]


def test_connection_failure_is_actionable(bridge):
    def unavailable():
        raise OSError("unavailable")
    dispatcher = Dispatcher(factory=unavailable)
    try:
        health = Bridge(bridge.store, dispatcher).health()
        assert not health["onenote_connected"] and "Cannot connect to OneNote" in health["error"]
    finally:
        dispatcher.close()


@pytest.mark.parametrize("reject_body", [False, True])
def test_create_receipt_shared_by_mcp_and_cli(bridge, enabled, app, monkeypatch, capsys, reject_body):
    server = make_server(bridge)
    def mcp(**params):
        reply = asyncio.run(server.call_tool("create_page", params))
        assert not reply.is_error
        return json.loads(reply.content[0].text)

    request = {"section_id": "S", "body": "Shared body"}
    token = mcp(**request)["preview_id"]
    if reject_body:
        monkeypatch.setattr(app, "update", Mock(side_effect=OneNoteError("UpdatePageContent", 0x80042010)))
    monkeypatch.setattr(cli, "Bridge", lambda: Bridge(bridge.store, Dispatcher(factory=lambda: app)))
    monkeypatch.setattr(sys, "argv", ["onenote-bridge", "create-page", "--section-id", "S",
                        "--body", request["body"], "--confirm", "--preview-id", token])
    assert cli.main() == int(reject_body)
    cli_result = json.loads(capsys.readouterr().out)
    assert cli_result == mcp(**request, preview_id=token, confirm=True, dry_run=False)
    assert cli_result["page_created"] and cli_result["status"] == "partial_success"
    assert cli_result["suggested_title"] is None and cli_result["title_applied"] is False
    assert cli_result["content_status"] == ("not_written" if reject_body else "written")
    assert "manually" in cli_result["action_required"] and app.creates == 1


def test_mcp_read_errors_are_sanitized_and_match_absent_policy(bridge, app, monkeypatch):
    server = make_server(bridge)
    with pytest.raises(ToolError) as absent:
        asyncio.run(server.call_tool("read_page", {"page_id": "ABSENT"}))
    assert type(absent.value) is ToolError and "0x80042005" in str(absent.value)

    original_hierarchy = app.hierarchy
    monkeypatch.setattr(
        app, "hierarchy",
        lambda start="", scope=4: original_hierarchy(start, scope).replace(
            'ID="S"', 'ID="S" encrypted="true"'),
    )
    with pytest.raises(ToolError) as excluded:
        asyncio.run(server.call_tool("read_page", {"page_id": "P"}))
    assert type(excluded.value) is ToolError and str(excluded.value) == str(absent.value)

    monkeypatch.setattr(app, "hierarchy", original_hierarchy)
    with pytest.raises(ToolError) as unindexed:
        asyncio.run(server.call_tool("find_related_pages", {"page_id": "P"}))
    assert type(unindexed.value) is ToolError and "refresh_index" in str(unindexed.value)

    def unavailable():
        raise OSError("unavailable")
    offline = Dispatcher(factory=unavailable)
    try:
        offline_server = make_server(Bridge(bridge.store, offline))
        with pytest.raises(ToolError) as offline_error:
            asyncio.run(offline_server.call_tool("list_notebooks", {}))
        assert type(offline_error.value) is ToolError
        assert "Cannot connect to OneNote" in str(offline_error.value)
    finally:
        offline.close()


def test_stdio_client_receives_read_results_and_actionable_write_denial(tmp_path):
    async def check():
        params = StdioServerParameters(command=sys.executable, args=["-m", "onenote_bridge", "serve"],
                                       env={"LOCALAPPDATA": str(tmp_path), "ONENOTE_WRITE_ENABLED": "0"})
        async with Client(params) as client:
            status = await client.call_tool("index_status", {})
            assert json.loads(status.content[0].text)["page_count"] == 0
            denial = await client.call_tool("append_page", {"page_id": "P", "body": "private draft",
                                            "dry_run": False, "confirm": True})
            assert denial.is_error and "Writing is disabled" in denial.content[0].text
            assert "private draft" not in denial.content[0].text
    asyncio.run(check())
