import sqlite3
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from onenote_bridge.models import Q
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.permissions import secure_storage
from onenote_bridge.writes import WriteService


@pytest.fixture
def legacy(tmp_path, bridge):
    path = tmp_path / "legacy" / "index.sqlite3"
    secure_storage(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript((Path(__file__).parent / "fixtures/synthetic/v0-audit.sql").read_text())
    return WriteService(Database(path), bridge.dispatcher)


def test_missing_scope_does_not_block_two_sections(legacy, app, monkeypatch):
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    rooms = {}
    get_tree, create = app.hierarchy, app.create
    def tree():
        root = ET.fromstring(get_tree())
        first = root.find(".//" + Q + "Section")
        other = ET.SubElement(root.find(Q + "Notebook"), Q + "Section", ID="S2")
        for page in list(first):
            if rooms.get(page.get("ID")) == "S2":
                first.remove(page)
                other.append(page)
        return ET.tostring(root, encoding="unicode")
    def allocate(section):
        pid = create("S")
        rooms[pid] = section
        return pid
    monkeypatch.setattr(app, "hierarchy", tree)
    monkeypatch.setattr(app, "create", allocate)
    def submit(section, token):
        return legacy.create_page(section, body="new", dry_run=False, confirm=True, preview_id=token)
    old = "a" * 32
    with pytest.raises(ValueError):
        submit("S", old)
    for section in ("S", "S2"):
        assert submit(section, legacy.create_page(section, body="new")["preview_id"])["verified"]
    assert app.creates == 2 and len(legacy.audit.unresolved()) == 2
    assert legacy.audit.lookup(old)["section_id"] is None
    assert legacy.audit.lookup("completed")["result"] == "succeeded"


def test_resolution_preserves_evidence_and_rolls_back(legacy):
    audit = legacy.audit
    token = "a" * 32
    record = audit.show(token)
    assert record["state"] == "legacy_unresolved" and record["record"]["legacy_result"] == "started"
    args = ("confirmed_not_executed", "Checked synthetic section history")
    with pytest.raises(ValueError, match="Confirmation"):
        audit.resolve(token, *args)
    with pytest.raises(ValueError, match="Unknown"):
        audit.resolve("absent", *args, confirm=True)
    with legacy.store.connect() as db:
        db.execute("""CREATE TRIGGER inject BEFORE UPDATE OF result ON write_audit
                      BEGIN SELECT raise(ABORT,'test rollback'); END""")
    with pytest.raises(RuntimeError):
        audit.resolve(token, *args, confirm=True)
    assert audit.show(token) == record
    with legacy.store.connect() as db:
        db.execute("DROP TRIGGER inject")
    closed = audit.resolve(token, *args, confirm=True)
    decision = closed["resolution"]
    assert (decision["before_state"], decision["after_state"], decision["outcome"], decision["reason"]
            ) == ("legacy_unresolved", "manually_resolved", *args)
    assert decision["resolved_at"] and decision["actor"].startswith("S-1-")
    assert closed["record"]["legacy_result"] == "started" and closed["record"]["timestamp"] == "old"
    with pytest.raises(ValueError, match="already closed"):
        audit.resolve(token, *args, confirm=True)
    anonymous, = audit.unresolved()
    assert audit.show(anonymous["record_id"])["record"]["operation_id"] is None
    assert audit.show(token) == closed


def test_known_section_remains_scoped_until_closed(legacy, app, monkeypatch):
    token = "a" * 32
    with legacy.store.connect() as db:
        db.execute("UPDATE write_audit SET section_id='S' WHERE operation_id=?", (token,))
    monkeypatch.setenv("ONENOTE_WRITE_ENABLED", "1")
    preview = legacy.create_page("S", body="fresh")["preview_id"]
    options = {"dry_run": False, "confirm": True, "preview_id": preview}
    with pytest.raises(ValueError, match=token):
        legacy.create_page("S", body="fresh", **options)
    assert app.creates == 0
    legacy.audit.resolve(token, "abandoned", "Reviewed section and abandoned the old request", confirm=True)
    assert legacy.create_page("S", body="fresh", **options)["verified"] and app.creates == 1
    with pytest.raises(ValueError):
        legacy.create_page("S", body="fresh", dry_run=False, confirm=True, preview_id=token)
    assert app.creates == 1


def test_cli_review_and_read_only_status(legacy, monkeypatch, capsys):
    import json
    import sys

    from onenote_bridge import cli
    from onenote_bridge.core import Bridge
    from onenote_bridge.storage.audit import local_status

    # Bind both CLI paths exclusively to this synthetic v0 fixture.
    core = Bridge(legacy.store, legacy.dispatcher)
    monkeypatch.setattr(cli, "Bridge", lambda: core)
    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["onenote-bridge", "maintenance", "unresolved", *args])
        code = cli.main()
        capture = capsys.readouterr()
        return code, capture
    token = "a" * 32
    assert len(json.loads(invoke("list")[1].out)["items"]) == 2
    assert json.loads(invoke("show", token)[1].out)["state"] == "legacy_unresolved"
    assert invoke("show", "absent")[0] == 1
    code, capture = invoke("resolve", token, "--outcome", "confirmed_success", "--reason",
                           "Checked synthetic history", "--confirm")
    assert code == 0 and json.loads(capture.err)["record"]["operation_id"] == token
    assert json.loads(capture.out)["resolution"]["before_state"] == "legacy_unresolved"
    assert local_status(legacy.store.path, token)["state"] == "manually_resolved"


def test_original_schema_and_evidence_rollback_together(tmp_path):
    path = tmp_path / "rollback" / "index.sqlite3"
    secure_storage(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript((Path(__file__).parent / "fixtures/synthetic/v0-audit.sql").read_text())
        db.execute("""CREATE TRIGGER stop BEFORE UPDATE ON write_audit
                   BEGIN SELECT raise(ABORT,'injected migration failure'); END""")
        db.commit()
        schema = list(db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name"))
        rows = list(db.execute("SELECT * FROM write_audit"))
    from onenote_bridge.storage.audit import local_status
    assert local_status(path, "a" * 32)["state"] == "legacy_unresolved"
    with pytest.raises(RuntimeError, match="transaction"):
        Database(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert list(db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY name")) == schema
        assert list(db.execute("SELECT * FROM write_audit")) == rows
