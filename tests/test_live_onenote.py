"""Opt-in Office test. The only writable targets are allocated by this fixture."""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from tempfile import gettempdir, mkdtemp
from xml.etree import ElementTree as ET

import pytest

from onenote_bridge import cli
from onenote_bridge.com.client import BOOL, BSTR, I4, OUT, OneNoteError
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.core import Bridge
from onenote_bridge.parser.write_xml import change_xml
from onenote_bridge.server import make_server
from onenote_bridge.storage.database import Database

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
    dispatcher = Dispatcher()
    core = Bridge(Database(root / "index.sqlite3"), dispatcher)
    def open_object(app, name, parent, kind):
        return app._call("OpenHierarchy", (BSTR, BSTR, OUT, I4), name, parent, None, kind)

    try:
        book = dispatcher.call(lambda a: open_object(a, str(path), "", 1))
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
    old = core.dispatcher.call(lambda a: a.page(pid, binary=True))
    monkeypatch.setattr(cli, "Bridge", lambda: Bridge(core.store, Dispatcher()))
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
    assert request["body"] in content and body.replace("\t", "    ") in content
    delta = change_xml(pid, "must never appear", None, ET.fromstring(old))
    with pytest.raises(ValueError, match="target changed"):
        core.writes.append_page(pid, "outdated proposal", dry_run=False, confirm=True,
                                preview_id=stale["preview_id"])
    with pytest.raises(OneNoteError, match="0x80042010"):
        core.dispatcher.call(lambda a: a.update(delta, "2001-01-01T00:00:00Z"))
    assert "must never appear" not in core.read(pid, "markdown", 0, 1000)["content"]
