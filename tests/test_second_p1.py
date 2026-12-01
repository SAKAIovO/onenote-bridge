import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from xml.etree import ElementTree as ET

import pytest
from test_data_acl import descriptor

from onenote_bridge import cli, core
from onenote_bridge.com.client import OneNoteError
from onenote_bridge.models import Q
from onenote_bridge.server import make_server
from onenote_bridge.storage import audit
from onenote_bridge.storage.permissions import DataPermissions, sddl
from onenote_bridge.writes import Change, WriteService


@pytest.fixture(params=["cli", "mcp"])
def query(request, bridge, monkeypatch, capsys):
    if request.param == "cli":
        monkeypatch.setattr(core, "default_database", lambda: bridge.store.path)

        def status(token):
            monkeypatch.setattr(sys, "argv", ["onenote-bridge", "operation-status", token])
            assert cli.main() == 0
            return json.loads(capsys.readouterr().out)
    else:
        server = make_server(bridge)

        def status(token):
            reply = asyncio.run(server.call_tool("get_operation_status", {"operation_id": token}))
            assert not reply.is_error
            return json.loads(reply.content[0].text)
    return status


def test_status_observes_commit_after_pending_read(enabled, app, query, monkeypatch):
    token = enabled.append_page("P", "once")["preview_id"]
    queued, release = Event(), Event()
    dispatch, present = enabled.dispatcher.call, audit.owner_present

    def dispatch_after_read(task):
        queued.set()
        assert release.wait(10)
        return dispatch(task)

    monkeypatch.setattr(enabled.dispatcher, "call", dispatch_after_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(enabled.append_page, "P", "once", dry_run=False, confirm=True,
                             preview_id=token)
        try:
            assert queued.wait(10)
            pending = enabled.audit.lookup(token)
            assert pending["result"] == "pending"
            owner = enabled.audit.owner_lock(pending["submit_owner"])

            def finish_before_probe(name):
                if name == owner and not release.is_set():
                    release.set()
                    assert writer.result(timeout=10)["verified"] is True
                    assert not present(owner) and not present(enabled.audit.owner_lock(token))
                return present(name)

            monkeypatch.setattr(audit, "owner_present", finish_before_probe)
            result = query(token)
            assert release.is_set()
        finally:
            release.set()
    row = enabled.audit.lookup(token)
    receipt = json.loads(row["receipt"])
    assert row["result"] == "succeeded" and receipt["verified"] is True
    assert len(app.updates) == 1
    assert result["state"] == "succeeded"
    assert result == {"operation_id": token, "state": "succeeded",
                      "receipt": {k: receipt[k] for k in ("verified", "verification_scope")}}


def test_status_needs_durable_evidence_for_no_effect(enabled, app, query, monkeypatch):
    token = "f" * 32
    enabled.audit.preview(token, "hash", "revision", "B", "S")
    enabled.audit.reserve(token, Change("append", "P", "once"), "hash", "departed", None)

    def forbidden(*args):
        pytest.fail("status dispatched a COM task")

    monkeypatch.setattr(enabled.dispatcher, "call", forbidden)
    before = dict(enabled.audit.lookup(token))
    assert query(token) == {"operation_id": token, "state": "outcome_unknown",
                            "evidence_error": "submitter_unavailable"}
    assert dict(enabled.audit.lookup(token)) == before
    # Same conditional transition used when dispatch fails before the worker claims the row.
    enabled.audit.fail_pending(token)
    assert enabled.audit.lookup(token)["error_message"] == "stopped before execution"
    assert query(token) == {"operation_id": token, "state": "failed_no_effect"}
    assert not app.updates


@pytest.mark.parametrize("access", [
    "authorized", "moved_section", "moved_notebook", "wrong_page", "locked", "denied",
    "cleanup_fails", "unreadable", "no_hierarchy", "first_read_denied", "first_wrong_page",
    "moved_after_read",
])
def test_uncertain_update_snapshot_disposition(enabled, app, monkeypatch, access):
    original = app.pages["P"]
    token = enabled.append_page("P", "once")["preview_id"]
    update, page, hierarchy = app.update, app.page, app.hierarchy
    reads, probes, published_acl = [], [], []

    def lose_reply(*args):
        backup = Path(enabled.audit.lookup(token)["backup"])
        published_acl.append(sddl(descriptor(backup)))
        update(*args)
        raise OSError("reply lost after applying the outline")

    def read(pid, binary=False):
        if app.updates:
            reads.append(pid)
            if len(reads) == 1:
                if access == "first_read_denied":
                    raise OneNoteError("GetPageContent", 0x80070005)
                if access == "first_wrong_page":
                    return page(pid, binary).replace('ID="P"', 'ID="different"')
                raise OSError("transient first read failure")
            if access in ("denied", "cleanup_fails"):
                raise PermissionError("page read denied")
            if access == "unreadable":
                raise OSError("still unavailable")
            if access == "wrong_page":
                return page(pid, binary).replace('ID="P"', 'ID="different"')
        return page(pid, binary)

    def tree():
        xml = hierarchy()
        if reads:
            probes.append(True)
            if access == "no_hierarchy":
                raise OSError("scope unavailable")
            if access == "moved_section" or (access == "moved_after_read" and len(reads) == 2):
                return xml.replace('ID="S"', 'ID="other-section"')
            if access == "moved_notebook":
                return xml.replace('ID="B"', 'ID="other-book"')
            if access == "locked":
                return xml.replace('ID="S"', 'ID="S" locked="true"')
        return xml

    monkeypatch.setattr(app, "update", lose_reply)
    monkeypatch.setattr(app, "page", read)
    monkeypatch.setattr(app, "hierarchy", tree)
    if access == "cleanup_fails":
        unlink = Path.unlink

        def refuse_xml(path, **kwargs):
            if path.suffix == ".xml":
                raise PermissionError("cannot unlink")
            return unlink(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", refuse_xml)
    with pytest.raises(RuntimeError, match="unknown"):
        enabled.append_page("P", "once", dry_run=False, confirm=True, preview_id=token)
    row = enabled.audit.lookup(token)
    assert (row["page_id"], row["section_id"], row["notebook_id"]) == ("P", "S", "B")
    assert (row["result"], row["phase"], row["receipt"]) == ("unknown", "updating", None)
    assert len(app.updates) == 1
    marker = f"{Q}Outline/{Q}Meta[@name='OneNoteBridgeOperation'][@content='{token}']"
    assert len(ET.fromstring(app.pages["P"]).findall(marker)) == 1
    path = Path(row["backup"])
    events = enabled.audit.show(token)["backup_events"]
    assert path.name.endswith(token + ".xml") and events[1]["path"] == events[-1]["path"] == str(path)
    if access == "authorized":
        assert path.is_file() and path.read_bytes() == original.encode()
        assert [e["event"] for e in events] == ["preparing", "published", "retained"]
        assert [sddl(descriptor(path))] == published_acl
        DataPermissions().check(path, root=True)
        restarted = WriteService(enabled.store, enabled.dispatcher)
        assert restarted.audit.status(token) == {"operation_id": token, "state": "outcome_unknown"}
        assert Path(restarted.audit.lookup(token)["backup"]) == path and path.exists()
    elif access == "cleanup_fails":
        assert events[-1]["event"] == "critical_cleanup_failed" and path.exists()
        assert "cleanup failed" in row["error_message"]
        DataPermissions().check(path, root=True)
    else:
        assert [e["event"] for e in events] == ["preparing", "published", "removed"]
        assert not path.exists()
    if access in ("first_read_denied", "first_wrong_page"):
        assert reads == ["P"]
    elif access in ("moved_section", "moved_notebook", "locked", "no_hierarchy"):
        assert probes and reads == ["P"]
    else:
        assert probes and reads == ["P", "P"]
    assert len(app.updates) == 1
