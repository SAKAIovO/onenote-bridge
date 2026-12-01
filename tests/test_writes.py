import json
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from onenote_bridge.com.client import OneNote, OneNoteError
from onenote_bridge.models import Q
from onenote_bridge.parser.write_xml import change_xml, outline_text


def commit(preview):
    return {"preview_id": preview["preview_id"], "confirm": True, "dry_run": False}


def test_preview_allowed_when_read_only_and_commit_requires_opt_in(bridge, app):
    body = "synthetic private draft"
    preview = bridge.writes.append_page("P", body)
    assert preview["dry_run"] and preview["body"] == body
    with pytest.raises(PermissionError, match="disabled"):
        bridge.writes.append_page("P", body, **commit(preview))
    assert not app.updates and not (bridge.store.path.parent / "backups").exists()
    with bridge.store.connect() as db:
        assert body not in "\n".join(db.iterdump())


def test_confirmation_and_issued_preview_required(enabled, app):
    with pytest.raises(PermissionError, match="confirmation"):
        enabled.create_page("S", "Title", "text", dry_run=False)
    with pytest.raises(ValueError, match="preview_id"):
        enabled.create_page("S", "Title", "text", dry_run=False, confirm=True)
    with pytest.raises(ValueError, match="Preview"):
        enabled.create_page("S", "Title", "text", **commit({"preview_id": "0" * 32}))
    assert not app.creates


@pytest.mark.parametrize(("field", "value"), [
    ("section_id", "../section"), ("notebook_id", "B\x00"), ("title", " "), ("title", "a\nb"),
    ("title", "x" * 256), ("body", "a\x01"), ("body", "x" * 50001), ("body", "\ud800"),
], ids=["section", "notebook", "blank", "multiline", "title-limit", "control", "body-limit", "surrogate"])
def test_input_rejected(enabled, app, field, value):
    request = {"section_id": "S", "title": "Heading", "body": "paragraph", field: value}
    with pytest.raises(ValueError):
        enabled.create_page(**request)
    assert not app.creates


@pytest.mark.parametrize(("section", "book"), [("missing", None), ("G", None), ("S", "other")])
def test_section_must_exist_in_target_notebook(enabled, section, book):
    with pytest.raises(ValueError, match="section"):
        enabled.create_page(section, "Title", "body", notebook_id=book)


def test_page_id_and_missing_page(enabled):
    with pytest.raises(ValueError, match="page_id"):
        enabled.append_page("<Page/>", "text")
    with pytest.raises(OneNoteError, match="target page does not exist"):
        enabled.append_page("absent", "text")


def test_append_is_additive_and_backup_is_original(enabled, app):
    original = app.pages["P"]
    body = '<x a="y">&amp;\n\n中文 😀 ]]> end'
    preview = enabled.append_page("P", body)
    result = enabled.append_page("P", body, **commit(preview))
    assert result["verified"] and Path(result["backup"]).read_bytes() == original.encode()
    delta, stamp = app.updates[0]
    root = ET.fromstring(delta)
    assert list(root.attrib) == ["ID"] and len(root) == 1
    assert root[0].tag == Q + "Outline" and not root[0].get("objectID")
    assert outline_text(root[0]) == body
    assert float(root[0].find(Q + "Position").get("y")) > 125
    assert stamp == ET.fromstring(original).attrib["lastModifiedTime"]
    assert ET.fromstring(app.pages["P"]).find(Q + "Image").find(Q + "Data").text == "AQID"
    assert ET.fromstring(app.pages["P"]).find(f"{Q}Title/{Q}OE/{Q}T").text == "合成页面"
    assert enabled.append_page("P", body, **commit(preview)) == result
    assert len(app.updates) == 1


def test_create_is_single_use_and_bound_to_exact_request(enabled, app):
    preview = enabled.create_page("S", "<T>&", "First\r\nSecond", notebook_id="B")
    assert preview["suggested_title"] == "<T>&" and preview["title"] is None
    options = commit(preview)
    with pytest.raises(ValueError, match="Preview"):
        enabled.create_page("S", "different", "First\nSecond", notebook_id="B", **options)
    result = enabled.create_page("S", "<T>&", "First\nSecond", notebook_id="B", **options)
    assert result["page_id"] == "NEW-1" and result["title"] != "<T>&"
    assert result["page_created"] and result["status"] == "partial_success"
    assert result["suggested_title"] == "<T>&" and result["title_status"] == "manual_required"
    assert result["title_action"] == "skipped" and result["title_applied"] is False
    assert enabled.create_page("S", "<T>&", "First\nSecond", notebook_id="B", **options) == result
    assert app.creates == len(app.updates) == 1
    delta = ET.fromstring(app.updates[0][0])
    assert set(delta.attrib) == {"ID"} and [n.tag for n in delta] == [Q + "Outline"]
    assert outline_text(delta[0]) == "First\nSecond"
    row = enabled.audit.lookup(preview["preview_id"])
    saved = json.loads(row["receipt"])
    assert (row["result"], row["phase"]) == ("succeeded", "body_verified")
    assert saved["page_created"] and saved["content_status"] == "written" and saved["verified"]
    assert saved["verification_scope"] == "body" and saved["concurrency_guarantee"] == "none"
    assert saved["title_action"] == "skipped" and not saved["title_applied"]
    # A completed create spends its preview and leaves only its final audit record.
    with enabled.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM write_previews").fetchone()[0] == 0
        assert [r[0] for r in db.execute("SELECT operation_type FROM write_audit")] == ["create"]


def test_create_without_suggestion(enabled):
    preview = enabled.create_page("S", body="text")
    result = enabled.create_page("S", body="text", **commit(preview))
    assert preview["suggested_title"] is result["suggested_title"] is None
    assert result["content_status"] == "written" and result["title_applied"] is False


def test_changed_content_since_preview_even_with_same_timestamp(enabled, app):
    preview = enabled.append_page("P", "idea")
    app.pages["P"] = app.pages["P"].replace("进度", "计划")
    with pytest.raises(ValueError, match="target changed"):
        enabled.append_page("P", "idea", **commit(preview))
    assert not app.updates


def test_native_conflict_after_backup_is_reported_once(enabled, app, monkeypatch):
    preview = enabled.append_page("P", "idea")
    update = Mock(side_effect=OneNoteError("UpdatePageContent", 0x80042010))
    monkeypatch.setattr(app, "update", update)
    with pytest.raises(RuntimeError, match="page changed"):
        enabled.append_page("P", "idea", **commit(preview))
    assert update.call_count == 1
    assert not list((enabled.store.path.parent / "backups").iterdir())
    assert enabled.audit.show(preview["preview_id"])["backup_events"][-1]["event"] == "removed"
    with pytest.raises(ValueError, match="already used"):
        enabled.append_page("P", "idea", **commit(preview))


def test_backup_failure_prevents_update(enabled, app):
    (enabled.store.path.parent / "backups").write_text("occupied")
    preview = enabled.append_page("P", "idea")
    with pytest.raises(RuntimeError, match="backup failed"):
        enabled.append_page("P", "idea", **commit(preview))
    assert not app.updates


def test_edit_during_backup_refuses_even_if_com_time_is_unchanged(enabled, app, monkeypatch):
    from onenote_bridge import writes
    backup = writes.backup_page
    def edit_during_backup(*args):
        path = backup(*args)
        app.pages["P"] = app.pages["P"].replace("进度", "外部编辑")
        return path
    monkeypatch.setattr(writes, "backup_page", edit_during_backup)
    preview = enabled.append_page("P", "idea")
    with pytest.raises(RuntimeError, match="changed after backup"):
        enabled.append_page("P", "idea", **commit(preview))
    assert not app.updates


def test_edit_during_native_call_is_reported_on_readback(enabled, app, monkeypatch):
    update = app.update
    def concurrent_edit(*args):
        app.pages["P"] = app.pages["P"].replace("进度", "外部编辑")
        update(*args)
    monkeypatch.setattr(app, "update", concurrent_edit)
    preview = enabled.append_page("P", "idea")
    with pytest.raises(RuntimeError, match="objects changed"):
        enabled.append_page("P", "idea", **commit(preview))
    assert "外部编辑" in app.pages["P"] and len(app.updates) == 1


@pytest.mark.parametrize(("old", "new"), [('ID="P"', 'ID="wrong"'), ("2026-01-01", "invalid"),
                                          ("<Image ", "<broken! "), ('y="35"', 'y="nan"')])
def test_unusable_source_refused(enabled, app, old, new):
    app.pages["P"] = app.pages["P"].replace(old, new)
    with pytest.raises(ValueError):
        enabled.append_page("P", "text")
    assert not app.updates


def test_partial_creation_reports_id_and_cannot_replay(enabled, app, monkeypatch):
    preview = enabled.create_page("S", "Title", "private draft")
    monkeypatch.setattr(app, "update", Mock(side_effect=OneNoteError("UpdatePageContent", 0x80042001)))
    partial = enabled.create_page("S", "Title", "private draft", **commit(preview))
    assert partial["page_created"] and partial["page_id"] == "NEW-1"
    assert partial["status"] == "partial_success" and partial["content_status"] == "not_written"
    assert partial["error_code"] == "0x80042001"
    assert not partial["verified"] and partial["title_action"] == "skipped"
    assert partial["suggested_title"] == "Title" and "private draft" not in str(partial)
    with enabled.store.connect() as db:
        assert "private draft" not in "\n".join(db.iterdump())
    assert enabled.create_page("S", "Title", "private draft", **commit(preview)) == partial
    assert enabled.audit.lookup(preview["preview_id"])["result"] == "failed"
    assert app.creates == 1


def test_readback_mismatch_does_not_retry(enabled, app, monkeypatch):
    preview = enabled.append_page("P", "text")
    noop = Mock()
    monkeypatch.setattr(app, "update", noop)
    with pytest.raises(RuntimeError, match="read-back"):
        enabled.append_page("P", "text", **commit(preview))
    assert noop.call_count == 1


def test_native_update_forwards_utc_date_schema_and_force_false():
    adapter = OneNote.__new__(OneNote)
    adapter._call = Mock()
    delta = change_xml("P", "body", None)
    adapter.update(delta, "2026-01-01T08:00:00.000+08:00")
    name, _, xml, date, schema, force = adapter._call.call_args.args
    assert (name, xml, date, schema, force) == ("UpdatePageContent", delta, 46023, 2, 0)
    with pytest.raises(ValueError):
        adapter.update(delta, "1899-12-30T00:00:00Z")
    for unsafe in (delta.replace("Outline", "Title"), delta.replace('ID="P"', 'ID="P" name="New"')):
        with pytest.raises(ValueError, match="body outline"):
            adapter.update(unsafe, "2026-01-01T08:00:00.000+08:00")
    assert adapter._call.call_count == 1
