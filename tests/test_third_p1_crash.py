"""Fresh Windows processes, real NTFS snapshots and SQLite, synthetic OneNote only."""
import hashlib
import json
import multiprocessing
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import ntsecuritycon as nt
import pytest
import pywintypes
import win32file
import win32security as sec
from conftest import PAGE, FakeOneNote
from test_data_acl import descriptor, set_dacl

from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.models import hierarchy
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.permissions import DataPermissions
from onenote_bridge.writes import WriteService


def trace(root, event, **values):
    with (root / "trace.jsonl").open("a", encoding="utf8") as stream:
        stream.write(json.dumps({"event": event, "pid": os.getpid(), **values}) + "\n")


def journal(root, token):
    with closing(sqlite3.connect(root / "private" / "index.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        row = dict(db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone())
        events = [r[0] for r in db.execute("SELECT event FROM backup_events WHERE operation_id=? ORDER BY event_id",
                                           (token,))]
    return row, events


def loosen(path):
    acl = descriptor(path).GetSecurityDescriptorDacl()
    acl.AddAccessAllowedAce(sec.ACL_REVISION, nt.FILE_GENERIC_READ, sec.ConvertStringSidToSid("S-1-1-0"))
    set_dacl(path, acl)


def change_owner(path, patch):
    owner = sec.ConvertStringSidToSid("S-1-5-32-545")
    try:
        sec.SetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT, sec.OWNER_SECURITY_INFORMATION,
                                 owner, None, None, None)
        return "filesystem"
    except pywintypes.error as exc:
        if exc.winerror not in (5, 1307, 1314):
            raise
    # A standard token cannot assign an unrelated owner. Substitute only the owner
    # returned by Windows for this exact fixture file, leaving the real DACL intact.
    get_security = sec.GetSecurityInfo

    def descriptor_for_fixture(handle, kind, flags):
        sd = get_security(handle, kind, flags)
        name = win32file.GetFinalPathNameByHandle(handle, 0)
        if Path(name.removeprefix("\\\\?\\")) == path:
            sd.SetSecurityDescriptorOwner(owner, False)
        return sd

    patch.setattr(sec, "GetSecurityInfo", descriptor_for_fixture)
    return "injected_handle_owner"


def worker(root, mode, scenario):
    os.environ["ONENOTE_WRITE_ENABLED"] = "1"
    path = root / "private" / "index.sqlite3"
    app = FakeOneNote()
    pages = root / "pages.json"
    if pages.exists():
        app.pages = json.loads(pages.read_text(encoding="utf8"))
    elif scenario in ("utf16", "reencoded"):
        app.pages["P"] = '<?xml version="1.0" encoding="utf-16"?>' + PAGE
    token_file = root / "token"
    token = token_file.read_text() if token_file.exists() else None
    row = journal(root, token)[0] if token else None
    snapshot = Path(row["backup"]) if row and row["backup"] else None
    patch = pytest.MonkeyPatch()
    create, update, new_file, unlink = app.create, app.update, DataPermissions.new_file, Path.unlink

    def allocate(*args):
        trace(root, "CreateNewPage")
        return create(*args)

    def apply(*args, **kwargs):
        trace(root, "UpdatePageContent")
        update(*args, **kwargs)
        pages.write_text(json.dumps(app.pages), encoding="utf8")
        if mode == "writer":
            os._exit(73)

    def stage(permissions, name):
        handle = new_file(permissions, name)
        trace(root, "snapshot_created")
        return handle

    def remove(name, **kwargs):
        if name.parent != path.parent / "backups":
            return unlink(name, **kwargs)
        trace(root, "cleanup_attempt")
        if scenario == "cleanup_failure" and mode == "recover":
            raise PermissionError("synthetic unlink denial")
        unlink(name, **kwargs)
        trace(root, "unlinked")
        if scenario == "die_after_unlink" and mode == "recover":
            os._exit(74)

    app.create, app.update = allocate, apply
    patch.setattr(DataPermissions, "new_file", stage)
    patch.setattr(Path, "unlink", remove)
    if mode == "recover" and scenario == "dacl_cold":
        loosen(snapshot)
    if mode == "recover" and scenario == "owner_cold":
        trace(root, "owner_test", source=change_owner(snapshot, patch))
    with closing(Dispatcher(factory=lambda: app)) as dispatcher:
        service = WriteService(Database(path), dispatcher)
        submit = service.create_page if scenario == "create" else service.append_page
        target = "S" if scenario == "create" else "P"
        if mode == "writer":
            token = submit(target, body="body")["preview_id"]
            token_file.write_text(token)
            prepared = service.audit.prepared

            def stop_at_prepare(*args):
                if scenario == "renamed":
                    os._exit(73)
                prepared(*args)
                if scenario == "prepared":
                    os._exit(73)
            patch.setattr(service.audit, "prepared", stop_at_prepare)
        else:
            if mode == "recover" and scenario == "dacl":
                loosen(snapshot)
            if mode == "recover" and scenario == "unprotected":
                sec.SetNamedSecurityInfo(str(snapshot), sec.SE_FILE_OBJECT,
                                         sec.DACL_SECURITY_INFORMATION | sec.UNPROTECTED_DACL_SECURITY_INFORMATION,
                                         None, None, descriptor(snapshot).GetSecurityDescriptorDacl(), None)
                assert not descriptor(snapshot).GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
            if mode == "recover" and scenario == "wrong_path":
                sentinel = root / "other.xml"
                sentinel.write_bytes(b"synthetic sentinel")
                with service.store.connect() as db:
                    db.execute("UPDATE write_audit SET backup=? WHERE operation_id=?", (str(sentinel), token))
            if mode == "recover" and scenario == "owner":
                trace(root, "owner_test", source=change_owner(snapshot, patch))
            if mode == "recover" and scenario in ("corrupt", "modified"):
                DataPermissions().check(snapshot, root=True)
                snapshot.write_bytes(b"\xff" if scenario == "corrupt" else snapshot.read_bytes() + b" ")
                DataPermissions().check(snapshot, root=True)
            if mode == "recover" and scenario == "reencoded":
                text = snapshot.read_bytes().decode("utf-16")
                snapshot.write_bytes(b"\xfe\xff" + text.encode("utf-16-be"))
                assert snapshot.read_bytes().decode("utf-16") == text
            if scenario == "vanished":
                app.pages.pop("P", None)
            if scenario == "unverified":
                app.pages["P"] = PAGE
            get_tree, read = app.hierarchy, app.page
            probes = 0
            def tree():
                nonlocal probes
                probes += 1
                xml = get_tree()
                if scenario == "moved_section" or (scenario == "moved_late" and probes >= 4):
                    return xml.replace('ID="S"', 'ID="elsewhere"')
                if scenario == "moved_book":
                    return xml.replace('ID="B"', 'ID="elsewhere"')
                return xml
            def read_page(pid, binary=False):
                if scenario in ("denied", "cleanup_failure", "die_after_unlink") and mode != "retry":
                    raise PermissionError("synthetic original read denied")
                xml = read(pid, binary)
                return xml.replace('ID="P"', 'ID="different"') if scenario == "wrong_root" else xml
            app.hierarchy, app.page = tree, read_page
            if scenario == "die_before_success" and mode == "recover":
                record = service.audit.record
                def stop_at_success(op, **fields):
                    if fields.get("result") == "succeeded":
                        os._exit(74)
                    record(op, **fields)
                patch.setattr(service.audit, "record", stop_at_success)
            live = next((p for p in hierarchy(tree()).pages if p["page_id"] == row["page_id"]), {})
            trace(root, "recovery", live=[live.get(k) for k in ("page_id", "section_id", "notebook_id")])
        try:
            submit(target, body="body", preview_id=token, dry_run=False, confirm=True)
        except ValueError as exc:
            if mode == "writer" or token not in str(exc):
                raise
        if mode != "writer":
            live = next((p for p in hierarchy(app.hierarchy()).pages if p["page_id"] == row["page_id"]), {})
            trace(root, "recovery_after", live=[live.get(k) for k in ("page_id", "section_id", "notebook_id")])
    patch.undo()


def run_child(root, mode, scenario, exitcode):
    proc = multiprocessing.get_context("spawn").Process(target=worker, args=(root, mode, scenario))
    proc.start()
    proc.join(35)
    if proc.is_alive():
        proc.kill()
        proc.join()
        pytest.fail("synthetic process timed out")
    assert proc.exitcode == exitcode
    return proc.pid


@pytest.mark.parametrize(("scenario", "final", "event"), [
    ("normal", "succeeded", "published"), ("create", "succeeded", "published"),
    ("utf16", "succeeded", "published"), ("unverified", "unknown", "retained"),
    ("moved_section", "unknown", "removed"), ("moved_book", "unknown", "removed"),
    ("vanished", "unknown", "removed"), ("wrong_root", "unknown", "removed"),
    ("denied", "unknown", "removed"), ("dacl", "unknown", "removed"),
    ("dacl_cold", "unknown", "removed"), ("owner", "unknown", "removed"),
    ("owner_cold", "unknown", "removed"), ("modified", "unknown", "removed"),
    ("corrupt", "unknown", "removed"), ("reencoded", "unknown", "removed"),
    ("cleanup_failure", "unknown", "critical_cleanup_failed"),
    ("moved_late", "unknown", "removed"), ("unprotected", "unknown", "removed"), ("wrong_path", "unknown", "removed"),
    ("die_after_unlink", "unknown", "removed"), ("die_before_success", "succeeded", "published"),
    ("prepared", "failed", "removed"), ("renamed", "failed", "removed"),
])
def test_crashed_writer(tmp_path, scenario, final, event, record_property):
    writer = run_child(tmp_path, "writer", scenario, 73)
    token = (tmp_path / "token").read_text()
    before, start_events = journal(tmp_path, token)
    snapshot, = (tmp_path / "private" / "backups").glob("*.xml")
    original = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    assert before["result"] == "started" and before["before_hash"] == original
    ids = [before[k] for k in ("page_id", "section_id", "notebook_id")]
    assert ids == ["NEW-1" if scenario == "create" else "P", "S", "B"]
    trace_path = tmp_path / "trace.jsonl"
    def traces():
        return [json.loads(line) for line in trace_path.read_text(encoding="utf8").splitlines()]
    def counts():
        names = [e["event"] for e in traces()]
        return {name: names.count(name) for name in
                ("CreateNewPage", "UpdatePageContent", "snapshot_created", "cleanup_attempt", "unlinked")}
    baseline = counts()
    interrupted = scenario in ("die_after_unlink", "die_before_success")
    pids = [writer, run_child(tmp_path, "recover", scenario, 74 if interrupted else 0)]
    states = [[before["result"], before["phase"], start_events]]
    if interrupted:
        mid, mid_events = journal(tmp_path, token)
        states.append([mid["result"], mid["phase"], mid_events])
        pids.append(run_child(tmp_path, "retry", scenario, 0))
    after, events = journal(tmp_path, token)
    states.append([after["result"], after["phase"], events])
    assert after["result"] == final and events[-1] == event
    assert [after[k] for k in ("page_id", "section_id", "notebook_id")] == ids
    if scenario in ("modified", "corrupt", "reencoded"):
        assert "SHA-256" in after["error_message"]
    if event == "removed":
        assert "cleanup pending" not in after["error_message"]
    if scenario == "wrong_path":
        assert (tmp_path / "other.xml").read_bytes() == b"synthetic sentinel"
    if final == "succeeded":
        assert after["phase"] == "reconciled" and json.loads(after["receipt"])["verified"] is True
    if event in ("removed", "critical_cleanup_failed"):
        assert "retained" not in events
    assert snapshot.exists() == (event != "removed")
    if snapshot.exists():
        assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == original
    actual = counts()
    assert actual["CreateNewPage"] == baseline["CreateNewPage"] == int(scenario == "create")
    assert actual["UpdatePageContent"] == baseline["UpdatePageContent"] == int(scenario not in ("prepared", "renamed"))
    assert actual["snapshot_created"] == baseline["snapshot_created"] == 1
    assert actual["cleanup_attempt"] == int(event in ("removed", "critical_cleanup_failed"))
    assert actual["unlinked"] == int(event == "removed")
    live = [item["live"] for item in traces() if item["event"] == "recovery"]
    expected = {"vanished": [None] * 3, "moved_section": ["P", "elsewhere", "B"],
                "moved_book": ["P", "S", "elsewhere"]}.get(scenario, ids)
    assert live and all(seen == expected for seen in live)
    live_after = [item["live"] for item in traces() if item["event"] == "recovery_after"]
    assert live_after[-1] == (["P", "elsewhere", "B"] if scenario == "moved_late" else expected)
    retry = None
    if scenario in ("unverified", "cleanup_failure"):
        pids.append(run_child(tmp_path, "retry", scenario, 0))
        repeated, retry_events = journal(tmp_path, token)
        assert repeated["result"] == "unknown"
        assert retry_events == (events if scenario == "unverified" else [*events, "removed"])
        assert snapshot.exists() == (scenario == "unverified")
        retry = {"counts": counts(), "events": retry_events, "exists": snapshot.exists()}
        assert all(retry["counts"][key] == actual[key] for key in ("CreateNewPage", "UpdatePageContent", "snapshot_created"))
    record_property("snapshot_evidence", json.dumps({
        "operation_id": token, "processes": pids, "before_ids": ids, "live_ids": live, "after_ids": ids,
        "live_after": live_after, "retry": retry,
        "original_sha256": original, "before_counts": baseline, "after_counts": actual,
        "audit": states, "exists": event != "removed", "reason": after["error_message"],
        "owner_source": [v["source"] for v in traces() if v["event"] == "owner_test"]}))


def test_in_process_retention_rejects_modified_bytes(enabled, app, monkeypatch):
    token = enabled.append_page("P", "body")["preview_id"]
    update, read = app.update, app.page
    first_read = True

    def lost(*args):
        update(*args)
        path = Path(enabled.audit.lookup(token)["backup"])
        path.write_bytes(path.read_bytes() + b" ")
        DataPermissions().check(path, root=True)
        raise OSError("synthetic response loss")

    def unavailable_once(*args, **kwargs):
        nonlocal first_read
        if app.updates and first_read:
            first_read = False
            raise OSError("first read unavailable")
        return read(*args, **kwargs)

    monkeypatch.setattr(app, "update", lost)
    monkeypatch.setattr(app, "page", unavailable_once)
    with pytest.raises(RuntimeError, match="unknown"):
        enabled.append_page("P", "body", preview_id=token, dry_run=False, confirm=True)
    row = enabled.audit.lookup(token)
    assert row["result"] == "unknown" and "SHA-256" in row["error_message"]
    assert not Path(row["backup"]).exists() and len(app.updates) == 1 and app.creates == 0
    assert [e["event"] for e in enabled.audit.show(token)["backup_events"]] == ["preparing", "published", "removed"]
