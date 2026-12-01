from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
import win32file
from test_data_acl import descriptor, set_dacl

from onenote_bridge.com.client import OneNoteError
from onenote_bridge.models import Q
from onenote_bridge.storage.permissions import DataPermissions
from onenote_bridge.writes import read_backup


@pytest.mark.parametrize("change", ["initial", "locked_after_read", "moved_section", "moved_notebook"])
def test_revocation_never_creates_a_file(enabled, app, monkeypatch, change):
    args = ("P", "body")
    token = enabled.append_page(*args)["preview_id"]
    get_tree, read = app.hierarchy, app.page
    observed = []
    def page(*args, **kwargs):
        xml = read(*args, **kwargs)
        observed.append(True)
        return xml
    def tree():
        root = ET.fromstring(get_tree())
        if observed or change == "initial":
            if change == "moved_notebook":
                root.find(Q + "Notebook").set("ID", "elsewhere")
            else:
                section = root.find(".//" + Q + "Section")
                if change == "moved_section":
                    section.set("ID", "elsewhere")
                else:
                    section.set("locked", "true")
        return ET.tostring(root, encoding="unicode")
    monkeypatch.setattr(app, "page", page)
    monkeypatch.setattr(app, "hierarchy", tree)
    with pytest.raises(RuntimeError):
        enabled.append_page(*args, dry_run=False, confirm=True, preview_id=token)
    assert bool(observed) == (change != "initial")
    assert not app.updates and not (enabled.store.path.parent / "backups").exists()
    assert not enabled.audit.show(token)["backup_events"]


def test_loose_backup_directory_refuses_even_empty_staging_file(enabled, app):
    import ntsecuritycon as nt
    import win32security as sec

    folder = enabled.store.path.parent / "backups"
    folder.mkdir()
    acl = descriptor(folder).GetSecurityDescriptorDacl()
    acl.AddAccessAllowedAce(sec.ACL_REVISION, nt.FILE_GENERIC_READ, sec.ConvertStringSidToSid("S-1-1-0"))
    set_dacl(folder, acl)
    token = enabled.append_page("P", "body")["preview_id"]
    with pytest.raises(RuntimeError, match="backup failed"):
        enabled.append_page("P", "body", dry_run=False, confirm=True, preview_id=token)
    assert not list(folder.iterdir()) and not app.updates


def test_ntfs_descriptor_before_first_byte(enabled, app, monkeypatch):
    original = app.pages["P"]
    token = enabled.append_page("P", "body")["preview_id"]
    write = win32file.WriteFile
    observed = []
    def inspect(handle, raw):
        assert win32file.GetFileSize(handle) == 0
        DataPermissions().verify_handle(handle, root=True)
        observed.append(raw)
        return write(handle, raw)
    monkeypatch.setattr(win32file, "WriteFile", inspect)
    result = enabled.append_page("P", "body", dry_run=False, confirm=True, preview_id=token)
    assert observed == [original.encode()] and read_backup(Path(result["backup"])) == original
    assert [e["event"] for e in enabled.audit.show(token)["backup_events"]] == ["preparing", "published"]


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_cleanup_preserves_security_evidence(enabled, app, monkeypatch, cleanup_fails):
    token = enabled.append_page("P", "body")["preview_id"]
    def reject(*args):
        raise OneNoteError("UpdatePageContent", 0x80042010)
    monkeypatch.setattr(app, "update", reject)
    if cleanup_fails:
        unlink = Path.unlink
        def denied(path, **kwargs):
            if path.suffix == ".xml":
                raise PermissionError("denied")
            return unlink(path, **kwargs)
        monkeypatch.setattr(Path, "unlink", denied)
    with pytest.raises(RuntimeError):
        enabled.append_page("P", "body", dry_run=False, confirm=True, preview_id=token)
    last = enabled.audit.show(token)["backup_events"][-1]
    if cleanup_fails:
        assert last["event"] == "critical_cleanup_failed"
        DataPermissions().check(Path(last["path"]), root=True)
    else:
        assert last["event"] == "removed" and not Path(last["path"]).exists()
    assert not app.updates


def test_failed_staging_write_leaves_no_partial_file(enabled, app, monkeypatch):
    token = enabled.append_page("P", "body")["preview_id"]
    write = win32file.WriteFile
    def partial(handle, raw):
        write(handle, raw[:5])
        raise OSError("injected short write")
    monkeypatch.setattr(win32file, "WriteFile", partial)
    with pytest.raises(RuntimeError, match="backup failed"):
        enabled.append_page("P", "body", dry_run=False, confirm=True, preview_id=token)
    assert not app.updates and not list((enabled.store.path.parent / "backups").iterdir())
    assert [e["event"] for e in enabled.audit.show(token)["backup_events"]] == ["preparing", "removed"]
