import json
import multiprocessing
import os
import sqlite3
from contextlib import closing
from xml.etree import ElementTree as ET

import pytest
from conftest import PAGE, FakeOneNote

from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.models import Q
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.sync import digest
from onenote_bridge.writes import WriteService


def submit(token):
    return {"preview_id": token, "confirm": True, "dry_run": False}


def audit(path, token):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return dict(db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone())


def test_applied_append_with_lost_reply_is_reconciled_once(enabled, app, monkeypatch):
    token = enabled.append_page("P", "Exact append")["preview_id"]
    update = app.update
    original = app.pages["P"]
    def lost(*args):
        row = audit(enabled.store.path, token)
        assert (row["page_id"], row["before_hash"], row["body_hash"], row["result"]) == (
            "P", digest(original), digest("Exact append"), "started")
        update(*args)
        raise OSError("COM reply lost")
    monkeypatch.setattr(app, "update", lost)
    first = enabled.append_page("P", "Exact append", **submit(token))
    assert enabled.append_page("P", "Exact append", **submit(token)) == first
    fresh = enabled.append_page("P", "Exact append")["preview_id"]
    with pytest.raises(ValueError, match=token):
        enabled.append_page("P", "Exact append", **submit(fresh))
    row = audit(enabled.store.path, token)
    assert row["result"] == "succeeded" and row["phase"] == "reconciled"
    assert len(app.updates) == 1


def test_failed_backup_is_definitive_before_update(enabled, app):
    token = enabled.append_page("P", "idea")["preview_id"]
    (enabled.store.path.parent / "backups").touch()
    with pytest.raises(RuntimeError, match="backup failed"):
        enabled.append_page("P", "idea", **submit(token))
    assert audit(enabled.store.path, token)["result"] == "failed" and not app.updates


def test_external_edit_after_lost_reply_is_unknown_and_blocks_fresh_preview(enabled, app, monkeypatch):
    token = enabled.append_page("P", "Idea")["preview_id"]
    update = app.update
    def edit_and_lose(*args):
        update(*args)
        app.pages["P"] = app.pages["P"].replace("进度", "外部修改")
        raise OSError("COM reply lost")
    monkeypatch.setattr(app, "update", edit_and_lose)
    with pytest.raises(RuntimeError, match="unknown"):
        enabled.append_page("P", "Idea", **submit(token))
    with pytest.raises(ValueError, match="Manual review"):
        enabled.append_page("P", "Idea", **submit(token))
    other = enabled.append_page("P", "Idea")["preview_id"]
    with pytest.raises(ValueError, match=token):
        enabled.append_page("P", "Idea", **submit(other))
    assert audit(enabled.store.path, token)["result"] == "unknown" and len(app.updates) == 1


def test_create_id_committed_before_first_get_page(enabled, app, monkeypatch):
    token = enabled.create_page("S", "Requested", "body")["preview_id"]
    get_page = app.page
    observed = []
    def inspect(pid, **kwargs):
        row = audit(enabled.store.path, token)
        if not observed:
            assert (row["result"], row["phase"], row["page_id"], row["section_id"]) == (
                "started", "allocated", pid, "S")
            assert row["timestamp"] and row["requested_title"] == "Requested"
            assert json.loads(row["prior_ids"]) == ["P"]
        observed.append(pid)
        return get_page(pid, **kwargs)
    monkeypatch.setattr(app, "page", inspect)
    result = enabled.create_page("S", "Requested", "body", **submit(token))
    assert observed and result["page_id"] == "NEW-1" and result["verified"]


def test_same_stamp_foreign_title_before_native_preflight_is_preserved(enabled, app, monkeypatch):
    token = enabled.create_page("S", "Requested", "body")["preview_id"]
    update = app.update
    def competing_title(delta, stamp, **kwargs):
        pid = ET.fromstring(delta).attrib["ID"]
        changed = ET.fromstring(app.pages[pid])
        assert changed.attrib["lastModifiedTime"] == stamp
        title = ET.SubElement(ET.SubElement(changed, Q + "Title"), Q + "OE")
        ET.SubElement(title, Q + "T").text = "Other editor"
        app.pages[pid] = ET.tostring(changed, encoding="unicode")
        update(delta, stamp, **kwargs)
    monkeypatch.setattr(app, "update", competing_title)
    result = enabled.create_page("S", "Requested", "body", **submit(token))
    row = audit(enabled.store.path, token)
    assert row["result"] == "succeeded" and result["title"] == "Other editor"
    assert result["title_action"] == "skipped" and result["content_status"] == "written"
    assert "Other editor" in app.pages[row["page_id"]] and len(app.updates) == 1


@pytest.mark.parametrize("finished", [True, False])
def test_legacy_create_replay_never_claims_title_was_skipped(enabled, app, finished):
    args = ("S", "Old suggestion", "body")
    token = enabled.create_page(*args)["preview_id"]
    result = enabled.create_page(*args, **submit(token))
    # Model the pre-fallback audit format in this synthetic database.
    legacy = {k: result[k] for k in ("operation", "operation_id", "page_id", "backup",
                                      "last_modified", "dry_run", "verified", "title_update_atomic")}
    with enabled.store.connect() as db:
        db.execute("""UPDATE write_audit SET phase=?1,result=?2,receipt=?3,legacy_phase=?1,legacy_result=?2,
                   review_id=operation_id,submit_owner=NULL,intent_hash=NULL,revision=NULL WHERE operation_id=?4""",
                   ("verified" if finished else "updating", "succeeded" if finished else "started",
                    json.dumps(legacy) if finished else None, token))
    if finished:
        replay = enabled.create_page(*args, **submit(token))
        assert replay["status"] == "historical_result" and replay["title_applied"] is None
        assert replay["title_action"] == "legacy_auto_write" and replay["concurrency_guarantee"] == "none"
        assert replay["title"] != args[1] and replay["suggested_title"] == args[1]
        assert json.loads(enabled.audit.lookup(token)["receipt"]) == legacy
    else:
        with pytest.raises(ValueError, match="unknown"):
            enabled.create_page(*args, **submit(token))
        assert enabled.audit.lookup(token)["receipt"] is None
    assert app.creates == len(app.updates) == 1


def test_create_unverified_body_blocks_new_confirmation(enabled, app, monkeypatch):
    token = enabled.create_page("S", body="body")["preview_id"]
    monkeypatch.setattr(app, "update", lambda *args, **kwargs: None)
    receipt = enabled.create_page("S", body="body", **submit(token))
    assert receipt["page_created"] and receipt["content_status"] == "unknown"
    assert receipt["verified"] is False and receipt["verification_scope"] is None
    assert receipt["title_action"] == "skipped" and enabled.audit.lookup(token)["result"] == "unknown"
    assert enabled.create_page("S", body="body", **submit(token)) == receipt
    fresh = enabled.create_page("S", body="body")["preview_id"]
    with pytest.raises(ValueError, match=token):
        enabled.create_page("S", body="body", **submit(fresh))
    assert app.creates == 1 and not app.updates


def child_submit(path, shared_pages, updates, token, operation, barrier, crash_at, queue):
    # This child has its own sqlite connections, COM dispatcher and OS mutex handles.
    os.environ["ONENOTE_WRITE_ENABLED"] = "1"
    app = FakeOneNote()
    app.pages, app.updates = shared_pages, updates
    dispatcher = Dispatcher(factory=lambda: app)
    service = WriteService(Database(path), dispatcher)
    record, create = service._record, app.create
    def stop_at_boundary(op, **fields):
        phase = fields.get("phase")
        if crash_at == "before_create" and phase == "creating":
            os._exit(73)
        if crash_at == "id_before_commit" and phase == "allocated":
            db = sqlite3.connect(path)
            db.execute("UPDATE write_audit SET page_id=? WHERE operation_id=?", (fields["page_id"], op))
            os._exit(73)
        if crash_at == "filled" and fields.get("result") == "succeeded":
            os._exit(73)
        record(op, **fields)
        if crash_at == "id_committed" and phase == "allocated":
            os._exit(73)
    def lost_create(section):
        pid = create(section)
        if crash_at == "before_return":
            os._exit(73)
        return pid
    app.create = lost_create
    service._record = stop_at_boundary
    try:
        if barrier is not None:
            barrier.wait(20)
        if operation == "create":
            result = service.create_page("S", "Requested", "body", **submit(token))
        else:
            result = service.append_page("P", "body", **submit(token))
        queue.put(result)
    finally:
        dispatcher.close()


@pytest.mark.parametrize(("cut", "phase", "state"), [
    ("before_create", "reserved", "failed"), ("before_return", "creating", "unknown"),
    ("id_before_commit", "creating", "unknown"), ("id_committed", "allocated", "failed"),
    ("filled", "updating", "succeeded")])
def test_create_process_death_and_read_only_recovery(enabled, app, cut, phase, state):
    token = enabled.create_page("S", "Requested", "body")["preview_id"]
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager:
        app.pages = manager.dict(app.pages)
        app.updates = manager.list()
        child = ctx.Process(target=child_submit, args=(enabled.store.path, app.pages, app.updates,
                            token, "create", None, cut, None))
        child.start()
        child.join(30)
        assert child.exitcode == 73
        row = audit(enabled.store.path, token)
        assert (row["phase"], row["result"], row["section_id"], row["requested_title"]) == (
            phase, "started", "S", "Requested")
        assert json.loads(row["prior_ids"]) == ["P"] and row["timestamp"]
        assert row["page_id"] == ("NEW-1" if phase in {"allocated", "updating"} else None)
        if phase == "creating":
            app.pages["Other"] = PAGE.replace('ID="P"', 'ID="Other"')
        if state == "succeeded":
            assert enabled.create_page("S", "Requested", "body", **submit(token))["verified"]
        elif phase == "allocated":
            result = enabled.create_page("S", "Requested", "body", **submit(token))
            assert result["page_created"] and result["content_status"] == "not_written"
            assert result["title_action"] == "skipped" and not result["verified"]
        else:
            with pytest.raises(ValueError, match=state):
                enabled.create_page("S", "Requested", "body", **submit(token))
        row = audit(enabled.store.path, token)
        assert row["result"] == state
        if phase == "creating":
            assert row["page_id"] is None and json.loads(row["candidate_ids"]) == ["NEW-1", "Other"]
        assert len(app.updates) == int(state == "succeeded") and app.creates == 0


@pytest.mark.parametrize("cut", [None, "filled"], ids=["two_writers", "audit_gap"])
def test_append_process_idempotency(enabled, app, cut):
    token = enabled.append_page("P", "body")["preview_id"]
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager:
        app.pages = manager.dict(app.pages)
        app.updates = manager.list()
        queue = manager.Queue()
        barrier = ctx.Barrier(2) if cut is None else None
        children = [ctx.Process(target=child_submit, args=(enabled.store.path, app.pages, app.updates,
                                token, "append", barrier, cut, queue)) for _ in range(2 if not cut else 1)]
        for child in children:
            child.start()
        for child in children:
            child.join(30)
            assert child.exitcode == (73 if cut else 0)
        result = enabled.append_page("P", "body", **submit(token))
        if not cut:
            replies = [queue.get(timeout=2), queue.get(timeout=2)]
            assert result in replies
            for reply in replies:
                assert reply == result or (reply["operation_id"] == token and
                                           reply["state"] in {"pending", "executing"} and not reply["verified"])
        assert len(app.updates) == 1 and result["verified"]
        assert audit(enabled.store.path, token)["result"] == "succeeded"
