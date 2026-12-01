"""Opt-in Office test. The only writable targets are allocated by this fixture."""
import asyncio
import json
import os
import shutil
import sys
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import gettempdir, mkdtemp
from xml.etree import ElementTree as ET

import pytest
from mcp import Client

from onenote_bridge import cli
from onenote_bridge.com.client import BOOL, BSTR, DATE, I4, OUT, SCHEMA, OneNote, OneNoteError
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.core import Bridge
from onenote_bridge.models import Q
from onenote_bridge.parser.onenote_xml import parse_page
from onenote_bridge.parser.write_xml import change_xml, outline_text
from onenote_bridge.server import make_server
from onenote_bridge.storage.database import Database
from onenote_bridge.writes import read_backup

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("ONENOTE_RUN_INTEGRATION") != "1",
    reason="requires opt-in and a local Windows desktop OneNote session")]


@pytest.fixture
def temporary_notebook():
    temp = Path(gettempdir()).resolve()
    if str(temp).startswith("\\\\"):
        pytest.skip("A local temporary directory is required")
    root = Path(mkdtemp(prefix="OneNoteBridge-test-", dir=temp)).resolve()
    assert root.parent == temp
    path = root / "SyntheticNotebook"
    assert not path.exists()
    owned = {"book": None, "section": None, "pages": set()}

    class ScopedOneNote(OneNote):
        def hierarchy(self, start="", scope=4):
            assert owned["book"] and start in {"", owned["book"]}
            node = ET.fromstring(super().hierarchy(owned["book"], scope))
            assert node.tag == Q + "Notebook" and node.get("ID") == owned["book"]
            assert Path(node.attrib["path"]).resolve() == path
            books = ET.Element(Q + "Notebooks")
            books.append(node)
            return ET.tostring(books, encoding="unicode")

        def create(self, section_id):
            assert section_id == owned["section"] and section_id
            pid = super().create(section_id)
            owned["pages"].add(pid)
            return pid

        def page(self, page_id, binary=False):
            assert page_id in owned["pages"]
            return super().page(page_id, binary)

        def link(self, page_id, web=False):
            assert page_id in owned["pages"]
            return super().link(page_id, web)

        def update(self, delta, last_modified, **kwargs):
            assert ET.fromstring(delta).attrib["ID"] in owned["pages"]
            return super().update(delta, last_modified, **kwargs)

    dispatcher = Dispatcher(factory=ScopedOneNote)
    core = Bridge(Database(root / "bridge" / "index.sqlite3"), dispatcher)
    def open_object(app, name, parent, kind):
        return app._call("OpenHierarchy", (BSTR, BSTR, OUT, I4), name, parent, None, kind)

    try:
        book = dispatcher.call(lambda a: open_object(a, str(path), "", 1))
        owned["book"] = book
        entry = next((b for b in core.tree(2).notebooks if b["notebook_id"] == book), None)
        if not entry or Path(entry["path"]).resolve() != path:
            pytest.fail("Could not verify ownership of the temporary notebook. Check it manually.")
        try:
            section = dispatcher.call(lambda a: open_object(a, "Synthetic.one", book, 3))
            matched = any(s["section_id"] == section and s["notebook_id"] == book
                          and Path(s["path"]).resolve() == path / "Synthetic.one"
                          for s in core.tree(3).sections)
            if not matched:
                pytest.fail("Could not verify temporary section identity.")
            owned["section"] = section
            yield core, book, section
        finally:
            dispatcher.call(lambda a: a._call("CloseNotebook", (BSTR, BOOL), book, 0))
            # Resolve and validate the specific test-owned directory just before cleanup.
            if root.resolve().parent != temp or path.resolve().parent != root:
                raise RuntimeError("Temporary notebook directory moved. Inspect manually.")
            shutil.rmtree(root)
    finally:
        dispatcher.close()


def test_real_create_read_append_backup_and_conflict(temporary_notebook, monkeypatch, capsys):
    core, book, section = temporary_notebook
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    server = make_server(core)
    def tool(name, **params):
        result = asyncio.run(server.call_tool(name, params))
        assert not result.is_error
        return json.loads(result.content[0].text)

    request = {"section_id": section, "notebook_id": book, "title": "Synthetic <&>",
               "body": "First <tag> &amp; 中文"}
    preview = tool("create_page", **request)
    created = tool("create_page", **request, dry_run=False, confirm=True, preview_id=preview["preview_id"])
    pid = created["page_id"]
    assert any(p["page_id"] == pid and p["section_id"] == section for p in core.tree(4).pages)
    assert request["body"] in core.read(pid, "markdown", 0, 1000)["content"]
    assert created["suggested_title"] == request["title"] and created["title_applied"] is False
    before = ET.fromstring(read_backup(Path(created["backup"])))
    initial = ET.fromstring(core.dispatcher.call(lambda a: a.page(pid, binary=True)))
    def heading(page):
        return [t.text for t in page.findall(f"{Q}Title//{Q}T")]
    assert heading(initial) == heading(before) and created["title"] != request["title"]
    assert [outline_text(o) for o in initial.findall(Q + "Outline")] == [request["body"]]
    manual = "Manually named synthetic page"
    with closing(Dispatcher(factory=core.dispatcher.factory, mutex=nullcontext)) as editor:
        editor.call(lambda other: edit_title(other, pid, manual))
    old = core.dispatcher.call(lambda a: a.page(pid, binary=True))
    monkeypatch.setattr(cli, "Bridge", lambda: Bridge(core.store, Dispatcher(factory=core.dispatcher.factory)))
    body = "Second  paragraph\tX\n\n第二行 😀 ]]>\n"
    command = ["onenote-bridge", "append-page", "--page-id", pid, "--body", body]
    monkeypatch.setattr(sys, "argv", command)
    assert cli.main() == 0
    token = json.loads(capsys.readouterr().out)["preview_id"]
    stale = core.writes.append_page(pid, "outdated proposal")
    monkeypatch.setattr(sys, "argv", [*command, "--confirm", "--preview-id", token])
    assert cli.main() == 0
    appended = json.loads(capsys.readouterr().out)
    assert Path(appended["backup"]).read_bytes() == old.encode("utf-8")
    content = tool("read_page", page_id=pid)["content"]
    assert appended["title"] == manual and content.startswith(f"# {manual}\n")
    assert request["body"] in content and body.replace("\t", "    ") in content
    next_body = "Another independent body update"
    more = tool("append_page", page_id=pid, body=next_body)
    assert tool("append_page", page_id=pid, body=next_body, preview_id=more["preview_id"],
                dry_run=False, confirm=True)["verified"]
    with closing(Dispatcher(factory=core.dispatcher.factory, mutex=nullcontext)) as editor:
        xml = editor.call(lambda a: a.page(pid, binary=True))
        assert parse_page(xml)["title"] == manual
        assert [outline_text(o) for o in ET.fromstring(xml).findall(Q + "Outline")] == [
            request["body"], body.replace("\t", "    "), next_body]
    delta = change_xml(pid, "must never appear", ET.fromstring(old))
    with pytest.raises(ValueError, match="target changed"):
        core.writes.append_page(pid, "outdated proposal", dry_run=False, confirm=True,
                                preview_id=stale["preview_id"])
    with pytest.raises(OneNoteError, match="0x80042010"):
        core.dispatcher.call(lambda a: a.update(delta, "2001-01-01T00:00:00Z"))
    assert "must never appear" not in core.read(pid, "markdown", 0, 1000)["content"]


def edit_title(client, pid, text):
    before = parse_page(client.page(pid, binary=True))
    change = ET.Element(Q + "Page", ID=pid)
    title = ET.SubElement(ET.SubElement(change, Q + "Title"), Q + "OE")
    ET.SubElement(title, Q + "T").text = text
    # Test-only external editor. Bridge's production adapter accepts body-only updates.
    stamp = datetime.fromisoformat(before["last_modified"])
    date = (stamp - datetime(1899, 12, 30, tzinfo=UTC)).total_seconds() / 86400
    client._call("UpdatePageContent", (BSTR, DATE, I4, BOOL),
                 ET.tostring(change, encoding="unicode"), date, SCHEMA, 0)
    after = parse_page(client.page(pid, binary=True))
    assert after["title"] == text
    return before, after


@pytest.mark.parametrize("timing", ["before_final_check", "after_final_check"])
def test_real_concurrent_title(temporary_notebook, monkeypatch, timing):
    core, book, section = temporary_notebook
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    adapter = core.dispatcher.factory
    # The second STA models an independent Office client, outside Bridge's mutex.
    editor = Dispatcher(factory=adapter, mutex=nullcontext)
    native = adapter._call
    observed = {}
    foreign = "External synthetic title"

    def interleave(client, method, types, *args, before_invoke=None):
        if method == "UpdatePageContent" and before_invoke:
            pid = ET.fromstring(args[0]).attrib["ID"]
            check = before_invoke
            def barrier():
                if timing == "after_final_check":
                    check()
                before, after = editor.call(lambda other: edit_title(other, pid, foreign))
                observed.update(pid=pid, before=before["last_modified"], after=after["last_modified"])
                if timing == "before_final_check":
                    check()
            before_invoke = barrier
        return native(client, method, types, *args, before_invoke=before_invoke)

    monkeypatch.setattr(adapter, "_call", interleave)
    try:
        args = (section, "Bridge synthetic title", "Synthetic body")
        token = core.writes.create_page(*args, notebook_id=book)["preview_id"]
        options = {"notebook_id": book, "dry_run": False, "confirm": True, "preview_id": token}
        receipt = core.writes.create_page(*args, **options)
        pid = observed["pid"]
        final_xml = core.dispatcher.call(lambda a: a.page(pid))
        final = parse_page(final_xml)["title"]
        assert editor.call(lambda a: parse_page(a.page(pid))) == parse_page(final_xml)
        row = core.writes.audit.lookup(token)
        assert row["page_id"] == pid
        assert parse_page(read_backup(Path(row["backup"])))["last_modified"] == observed["before"]
        same_stamp = observed["before"] == observed["after"]
        print(f"{timing}: before={observed['before']}, after={observed['after']}, "
              f"same_timestamp={same_stamp}, content={receipt['content_status']}, final={final!r}, "
              f"audit={row['result']}/{row['phase']}")
        if timing == "after_final_check":
            assert same_stamp, "This regression requires an observed equal native timestamp."
        assert final == receipt["title"] == foreign
        assert receipt["suggested_title"] == args[1] and receipt["title_update_atomic"] is False
        assert receipt["content_status"] == "written" and receipt["page_created"]
        outlines = ET.fromstring(final_xml).findall(Q + "Outline")
        assert [outline_text(o) for o in outlines] == [args[2]]
        assert (row["result"], row["phase"]) == ("succeeded", "body_verified")
        logged = json.loads(row["receipt"])
        assert logged["title_action"] == "skipped" and logged["title_applied"] is False
        assert logged["verification_scope"] == "body" and logged["concurrency_guarantee"] == "none"
        assert core.writes.create_page(*args, **options) == receipt
    finally:
        editor.close()


@pytest.mark.parametrize("timing", ["before_initial_read", "during_initial_read"])
@pytest.mark.parametrize("edit", ["title", "body"])
def test_real_initial_read_conflict_and_replay(temporary_notebook, monkeypatch, capsys, timing, edit):
    core, _, section = temporary_notebook
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    adapter = core.dispatcher.factory
    read = adapter.page
    request = {"section_id": section, "title": "Synthetic request", "body": "Synthetic body"}
    token = core.writes.create_page(**request)["preview_id"]
    confirmation = {**request, "dry_run": False, "confirm": True, "preview_id": token}
    prior = {p["page_id"] for p in core.tree(4).pages}
    foreign = "External initial edit"
    observed = {}
    with closing(Dispatcher(factory=adapter, mutex=nullcontext)) as editor:
        def external_edit(other, pid):
            if edit == "title":
                edit_title(other, pid, foreign)
            else:
                page = ET.fromstring(read(other, pid, binary=True))
                other.update(change_xml(pid, foreign, page), page.attrib["lastModifiedTime"])
                assert outline_text(ET.fromstring(read(other, pid)).find(Q + "Outline")) == foreign

        def first_read(client, pid, binary=False):
            if observed:
                return read(client, pid, binary)
            observed["pid"] = pid
            if timing == "before_initial_read":
                editor.call(lambda other: external_edit(other, pid))
                return read(client, pid, binary)
            # Real COM has supplied the snapshot. The service is still waiting for page().
            snapshot = read(client, pid, binary)
            editor.call(lambda other: external_edit(other, pid))
            return snapshot

        monkeypatch.setattr(adapter, "page", first_read)
        if timing == "before_initial_read":
            async def confirm_via_mcp():
                async with Client(make_server(core)) as client:
                    return await client.call_tool("create_page", confirmation)

            reply = asyncio.run(confirm_via_mcp())
            assert not reply.is_error
            result = json.loads(reply.content[0].text)
            stage = "reading newly created page"
        else:
            monkeypatch.setattr(cli, "Bridge", lambda: Bridge(core.store, Dispatcher(factory=adapter)))
            monkeypatch.setattr(sys, "argv", ["onenote-bridge", "create-page", "--section-id", section,
                                "--title", request["title"], "--body", request["body"],
                                "--confirm", "--preview-id", token])
            assert cli.main() == int(edit == "body")
            result = json.loads(capsys.readouterr().out)
            stage = "rechecking page after backup"
        pid = observed["pid"]
        assert result["operation_id"] == token and result["page_id"] == pid and result["page_created"]
        row = core.writes.audit.lookup(token)
        assert result["title_action"] == "skipped" and not result["title_applied"]
        assert core.writes.create_page(**confirmation) == result
        assert {p["page_id"] for p in core.tree(4).pages} == prior | {pid}
        xml = editor.call(lambda client: client.page(pid, binary=True))
        bodies = [outline_text(o) for o in ET.fromstring(xml).findall(Q + "Outline")]
        if edit == "title":
            assert row["result"] == "succeeded" and result["content_status"] == "written"
            assert parse_page(xml)["title"] == foreign and bodies == [request["body"]]
        else:
            assert (row["result"], row["error_message"], row["page_id"]) == ("failed", stage, pid)
            assert result["content_status"] == "not_written" and not result["verified"]
            assert bodies == [foreign]


def test_real_successive_client_titles(temporary_notebook):
    core, _, section = temporary_notebook
    first = core.dispatcher
    pid = first.call(lambda client: client.create(section))
    with closing(Dispatcher(factory=first.factory, mutex=nullcontext)) as second:
        _, committed = first.call(lambda client: edit_title(client, pid, "First synthetic edit"))
        seen, latest = second.call(lambda client: edit_title(client, pid, "Second synthetic edit"))
        assert seen["title"] == committed["title"]
        assert first.call(lambda client: parse_page(client.page(pid)))["title"] == latest["title"]
        print(f"successive clients: first={committed['last_modified']}, second={latest['last_modified']}")


def test_real_append_with_injected_reply_loss(temporary_notebook, monkeypatch):
    core, _, section = temporary_notebook
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    create_args = (section, "Synthetic recovery", "Original")
    preview = core.writes.create_page(*create_args)
    pid = core.writes.create_page(*create_args, dry_run=False, confirm=True,
                                  preview_id=preview["preview_id"])["page_id"]
    args = (pid, "Synthetic append with missing reply")
    token = core.writes.append_page(*args)["preview_id"]
    adapter = core.dispatcher.factory
    update = adapter.update
    calls = []
    def lost_reply(client, delta, stamp):
        update(client, delta, stamp)
        calls.append(pid)
        raise OSError("injected reply loss after native success")
    monkeypatch.setattr(adapter, "update", lost_reply)
    options = {"dry_run": False, "confirm": True, "preview_id": token}
    result = core.writes.append_page(*args, **options)
    assert core.writes.append_page(*args, **options) == result
    assert result["verified"] and calls == [pid]
    with core.store.connect() as db:
        row = db.execute("SELECT result,phase FROM write_audit WHERE operation_id=?", (token,)).fetchone()
        assert tuple(row) == ("succeeded", "reconciled")
    xml = core.dispatcher.call(lambda a: a.page(pid, binary=True))
    assert len(ET.fromstring(xml).findall(f"{Q}Outline/{Q}Meta[@content='{token}']")) == 1


@pytest.mark.parametrize("operation", ["create", "append"])
def test_real_unknown_never_reissues_mutation(temporary_notebook, monkeypatch, operation):
    core, _, section = temporary_notebook
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    adapter = core.dispatcher.factory
    calls = []
    prior = {p["page_id"] for p in core.tree(4).pages}
    if operation == "create":
        method, target = core.writes.create_page, section
        create = adapter.create
        def lost(client, section_id):
            calls.append(create(client, section_id))
            raise TimeoutError("injected lost allocation response")
        monkeypatch.setattr(adapter, "create", lost)
    else:
        target = core.dispatcher.call(lambda app: app.create(section))
        method = core.writes.append_page
        update, page = adapter.update, adapter.page
        def uncertain(client, *args):
            update(client, *args)
            calls.append(target)
            raise TimeoutError("injected lost update response")
        def unavailable(client, pid, binary=False):
            if calls:
                raise OSError("injected readback unavailable")
            return page(client, pid, binary)
        monkeypatch.setattr(adapter, "update", uncertain)
        monkeypatch.setattr(adapter, "page", unavailable)
    token = method(target, body="Only once")["preview_id"]
    opts = {"preview_id": token, "confirm": True, "dry_run": False}
    with pytest.raises(RuntimeError, match="unknown"):
        method(target, body="Only once", **opts)
    for _ in range(2):
        assert core.get_operation_status(token)["state"] == "outcome_unknown"
        with pytest.raises(ValueError, match="Manual review"):
            method(target, body="Only once", **opts)
    assert len(calls) == 1
    with closing(Dispatcher(factory=adapter, mutex=nullcontext)) as editor:
        after = {p["page_id"] for p in Bridge(core.store, editor).tree(4).pages}
        assert after == prior | {calls[0]}
        if operation == "append":
            xml = editor.call(lambda app: page(app, target, True))
            outlines = ET.fromstring(xml).findall(Q + "Outline")
            assert [outline_text(o) for o in outlines] == ["Only once"]
