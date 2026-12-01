"""Access checks operate on synthetic hierarchies, even if GetPageContent still answers."""
import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from onenote_bridge import cli
from onenote_bridge.models import Q
from onenote_bridge.search.engine import search
from onenote_bridge.server import make_server
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.sync import refresh


@pytest.mark.parametrize("fts", [True, False], ids=["fts", "substring"])
def test_encryption_lock_relock_and_eviction(bridge, app, monkeypatch, capsys, fts):
    store = Database(bridge.store.path, enable_fts=fts)
    bridge.store = store
    hierarchy = app.hierarchy
    flags = {}
    def live(*args):
        tree = ET.fromstring(hierarchy(*args))
        tree.find(".//" + Q + "Section").attrib.update(flags)
        return ET.tostring(tree, encoding="unicode")
    monkeypatch.setattr(app, "hierarchy", live)
    app.pages["P"] = app.pages["P"].replace("合成页面", "SecretHeading").replace("研究", "SecretBody")
    refresh(store, bridge.dispatcher)
    lookup = lambda term: search(store, term, dispatcher=bridge.dispatcher)["results"]
    assert lookup("SecretHeading") and lookup("SecretBody")
    assert "secretbody" in bridge.related("P", 3)["keywords"]
    with store.connect() as db:
        db.execute("INSERT INTO dirty_pages VALUES('P','pending')")
    flags.update(encrypted="true", locked="1")
    server = make_server(bridge)
    def tool(name, **args):
        return asyncio.run(server.call_tool(name, args))
    assert json.loads(tool("search_pages", query="SecretBody").content[0].text)["results"] == []
    for term in ("SecretHeading", "SecretBody"):
        assert lookup(term) == []
    for name in ("read_page", "get_page_link", "find_related_pages"):
        with pytest.raises(ToolError) as denied:
            tool(name, page_id="P")
        assert "Secret" not in str(denied.value)
    assert json.loads(tool("list_pages", section_id="S").content[0].text)["items"] == []
    with store.connect() as db:
        for table in ("pages", "page_fts", "dirty_pages"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert db.execute("SELECT 1 FROM sections WHERE section_id='S'").fetchone() is None
        assert db.execute("SELECT 1 FROM page_fts WHERE page_fts MATCH 'secretbody'").fetchone() is None
    for file in (store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")):
        if file.exists():
            raw = file.read_bytes().lower()
            assert b"secretbody" not in raw and b"secretheading" not in raw

    # Unlocked but encrypted sections remain excluded, including when writes are disabled.
    flags.update(locked="false")
    assert refresh(store, bridge.dispatcher)["page_count"] == 0
    monkeypatch.setattr(cli, "Bridge", lambda: bridge)
    monkeypatch.setattr(sys, "argv", ["onenote-bridge", "read-page", "P"])
    assert cli.main() == 1 and "Secret" not in capsys.readouterr().out


@pytest.mark.parametrize("unknown", ["bad_flag", "missing_page", "com_offline"])
def test_unconfirmed_access_never_uses_cached_data(bridge, app, monkeypatch, unknown):
    refresh(bridge.store, bridge.dispatcher)
    hierarchy = app.hierarchy
    def uncertain(*args):
        if unknown == "com_offline":
            raise RuntimeError("COM unavailable")
        root = ET.fromstring(hierarchy(*args))
        section = root.find(".//" + Q + "Section")
        if unknown == "bad_flag":
            section.set("encrypted", "unknown")
        else:
            section.remove(section.find(Q + "Page"))
        return ET.tostring(root, encoding="unicode")
    monkeypatch.setattr(app, "hierarchy", uncertain)
    if unknown == "com_offline":
        with pytest.raises(RuntimeError, match="unavailable"):
            search(bridge.store, "研究", dispatcher=bridge.dispatcher)
    else:
        assert not search(bridge.store, "研究", dispatcher=bridge.dispatcher)["results"]
    with bridge.store.connect() as db:
        assert db.execute("SELECT count(*) FROM pages").fetchone()[0] == 0
    with pytest.raises(RuntimeError):
        bridge.read("P", "markdown", 0, 40)
    monkeypatch.setattr(app, "hierarchy", hierarchy)
    assert refresh(bridge.store, bridge.dispatcher)["updated"] == 1


def test_legacy_cache_migration_scrubs_orphan_fts_and_preserves_audit(tmp_path, app, monkeypatch):
    from onenote_bridge.storage.permissions import secure_storage
    path = tmp_path / "private" / "index.sqlite3"
    secure_storage(path)
    legacy_tree = ET.fromstring(app.hierarchy())
    section = legacy_tree.find(".//" + Q + "Section")
    section.set("encrypted", "true")
    section.set("locked", "false")
    # v0.1 cached an unlocked encrypted page without recording its protection state.
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""PRAGMA journal_mode=WAL;
            CREATE TABLE pages(page_id TEXT PRIMARY KEY,section_id TEXT,notebook_id TEXT,title TEXT,
                               content_text TEXT,last_modified TEXT,page_link TEXT,content_hash TEXT,indexed_at TEXT);
            INSERT INTO pages VALUES('P','S','B','LegacySecret','ProtectedBody','','private-link','','');
            CREATE TABLE dirty_pages(page_id TEXT PRIMARY KEY,operation_id TEXT NOT NULL);
            INSERT INTO dirty_pages VALUES('P','legacy');
            CREATE VIRTUAL TABLE page_fts USING fts5(title,body);
            INSERT INTO page_fts VALUES('LegacySecret','OrphanKeyword');
            CREATE TABLE write_audit(operation_id TEXT PRIMARY KEY,operation_type TEXT,page_id TEXT,
                timestamp TEXT,before_hash TEXT,after_hash TEXT,result TEXT,error_message TEXT);
            INSERT INTO write_audit VALUES('legacy','append','P','start','hash',NULL,
                                           'failed','submitting page update');""")
    section.set("locked", "true")
    monkeypatch.setattr(app, "hierarchy", lambda: ET.tostring(legacy_tree, encoding="unicode"))
    store = Database(path, enable_fts=False)
    with store.connect() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='page_fts'").fetchone() is None
        assert tuple(db.execute("SELECT operation_id,result FROM write_audit").fetchone()) == ("legacy", "unknown")
    from onenote_bridge.com.dispatcher import Dispatcher
    from onenote_bridge.core import Bridge
    dispatcher = Dispatcher(factory=lambda: app)
    try:
        assert not search(store, "ProtectedBody", dispatcher=dispatcher)["results"]
        with pytest.raises(RuntimeError):
            Bridge(store, dispatcher).read("P", "markdown", 0, 300)
    finally:
        dispatcher.close()
    assert b"protectedbody" not in path.read_bytes().lower()
    assert b"legacysecret" not in path.read_bytes().lower()
    assert b"orphankeyword" not in path.read_bytes().lower()


def test_wal_reader_blocks_disclosure_until_checkpoint_can_finish(bridge, app, monkeypatch):
    from contextlib import contextmanager

    store = bridge.store
    refresh(store, bridge.dispatcher)
    connect = store.connect
    @contextmanager
    def short_timeout():
        with connect() as db:
            db.execute("PRAGMA busy_timeout=50")
            yield db
    monkeypatch.setattr(store, "connect", short_timeout)
    hierarchy = app.hierarchy
    def encrypted():
        root = ET.fromstring(hierarchy())
        root.find(".//" + Q + "Section").set("encrypted", "1")
        return ET.tostring(root, encoding="unicode")
    monkeypatch.setattr(app, "hierarchy", encrypted)
    with closing(sqlite3.connect(store.path)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM pages").fetchone()[0] == 1
        with pytest.raises(RuntimeError, match="cleanup pending"):
            search(store, "研究", dispatcher=bridge.dispatcher)
        with connect() as db:
            assert db.execute("SELECT 1 FROM cache_cleanup").fetchone()
            assert not db.execute("SELECT 1 FROM pages").fetchone()
    assert search(store, "研究", dispatcher=bridge.dispatcher)["results"] == []
    with connect() as db:
        assert not db.execute("SELECT 1 FROM cache_cleanup").fetchone()



def test_lock_during_ranking_discards_the_result(bridge, app, monkeypatch):
    refresh(bridge.store, bridge.dispatcher)
    hierarchy = app.hierarchy
    calls = 0
    def changed():
        nonlocal calls
        calls += 1
        root = ET.fromstring(hierarchy())
        if calls == 2:
            root.find(".//" + Q + "Section").set("locked", "true")
        return ET.tostring(root, encoding="unicode")
    monkeypatch.setattr(app, "hierarchy", changed)
    with pytest.raises(PermissionError, match="Hierarchy changed"):
        search(bridge.store, "研究", dispatcher=bridge.dispatcher)
    assert bridge.store.status()["page_count"] == 0
