import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import ntsecuritycon as nt
import pytest
import pywintypes
import win32api
import win32con
import win32file
import win32security as sec

from onenote_bridge.storage import acl_migration
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.permissions import DataPermissions
from onenote_bridge.writes import backup_page


def descriptor(path):
    return sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION)


def set_dacl(path, acl):
    sec.SetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION |
                             sec.PROTECTED_DACL_SECURITY_INFORMATION, None, None, acl, None)


def test_current_token_and_group_only_tokens_on_sqlite_sidecars(tmp_path):
    # The parent represents a pre-existing, loosely shared LOCALAPPDATA.
    all_users = sec.ConvertStringSidToSid("S-1-1-0")
    parent = descriptor(tmp_path).GetSecurityDescriptorDacl()
    parent.AddAccessAllowedAceEx(sec.ACL_REVISION, 3, nt.FILE_GENERIC_READ, all_users)
    set_dacl(tmp_path, parent)
    parent_before = str(sec.ConvertSecurityDescriptorToStringSecurityDescriptor(descriptor(tmp_path), 1, 4))
    root = tmp_path / "OneNoteBridge"
    store = Database(root / "index.sqlite3")
    assert descriptor(root).GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
    assert sec.ConvertSecurityDescriptorToStringSecurityDescriptor(descriptor(tmp_path), 1, 4) == parent_before
    with store.connect() as db, closing(sec.OpenProcessToken(
            win32api.GetCurrentProcess(), win32con.TOKEN_DUPLICATE | win32con.TOKEN_QUERY)) as token:
        db.execute("UPDATE sync_state SET status='acl-test'")
        db.commit()
        user = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
        paths = [root, store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")]
        snapshot = backup_page(root / "backups", "<synthetic/>", "demo")
        paths.extend([snapshot, snapshot.parent])
        for path in paths:
            acl = descriptor(path).GetSecurityDescriptorDacl()
            aces = [acl.GetAce(i) for i in range(acl.GetAceCount())]
            assert {sec.ConvertSidToStringSid(ace[2]) for ace in aces} == {
                user, "S-1-5-18", "S-1-5-32-544"}
            assert all(a[0][0] == sec.ACCESS_ALLOWED_ACE_TYPE and a[1] == nt.FILE_ALL_ACCESS for a in aces)
        groups = [all_users, sec.ConvertStringSidToSid("S-1-5-32-545"),
                  sec.ConvertStringSidToSid("S-1-5-11")]
        try:
            groups.append(sec.LookupAccountName(None, "CodexSandboxUsers")[0])
        except pywintypes.error as exc:
            if exc.winerror != 1332:
                raise
        for group in groups:
            with closing(sec.CreateRestrictedToken(token, 1, [], [], [(group, 0)])) as restricted:
                sec.ImpersonateLoggedOnUser(restricted)
                try:
                    for path in paths[1:-1]:
                        with pytest.raises(pywintypes.error) as denied:
                            win32file.CreateFile(str(path), win32con.GENERIC_READ, 7, None,
                                                 win32con.OPEN_EXISTING, 0, None).Close()
                        assert denied.value.winerror == 5
                finally:
                    sec.RevertToSelf()
        assert db.execute("SELECT status FROM sync_state").fetchone()[0] == "acl-test"


def test_existing_explicit_aces_are_repaired(tmp_path):
    root = tmp_path / "legacy"
    store = Database(root / "index.sqlite3")
    # A terminated writer leaves real WAL and SHM files available for offline repair.
    writer = """import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("UPDATE sync_state SET status='existing'")
db.commit()
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", writer, str(store.path)], check=True)
    paths = [root, store.path, Path(str(store.path) + "-wal"), Path(str(store.path) + "-shm")]
    for path in paths:
        acl = descriptor(path).GetSecurityDescriptorDacl()
        acl.AddAccessAllowedAce(sec.ACL_REVISION, nt.FILE_GENERIC_READ,
                                sec.ConvertStringSidToSid("S-1-5-11"))
        set_dacl(path, acl)
    with pytest.raises(PermissionError, match="dry-run"):
        Database(store.path)
    before = acl_migration.maintain(store.path, "repair-acl")
    assert all("S-1-5-11" in obj["remove"] for obj in before["objects"])
    snapshot = acl_migration.save_snapshot(root, before, DataPermissions())
    extra = root / "backups"
    extra.mkdir()
    with pytest.raises(PermissionError, match="changed since"):
        acl_migration.maintain(store.path, "repair-acl", apply=True, backup_id=snapshot)
    extra.rmdir()
    assert acl_migration.maintain(store.path, "repair-acl") == before
    repair = acl_migration.maintain(store.path, "repair-acl", apply=True, backup_id=snapshot)
    assert repair["backup_id"] == snapshot
    assert repair["changed"] == len(paths)
    for path in paths:
        acl = descriptor(path).GetSecurityDescriptorDacl()
        assert all(sec.ConvertSidToStringSid(acl.GetAce(i)[2]) != "S-1-5-11"
                   for i in range(acl.GetAceCount()))
    saved = acl_migration.snapshot_path(root, repair["backup_id"])
    policy = DataPermissions()
    policy.check(saved.parent, True, root=True)
    policy.check(saved)
    acl_migration.maintain(store.path, "restore-acl", backup_id=repair["backup_id"], apply=True)
    assert acl_migration.maintain(store.path, "repair-acl") == before
    acl_migration.maintain(store.path, "repair-acl", apply=True)
    assert Database(store.path).status()["status"] == "existing"


def test_acl_failure_stops_before_sqlite_open(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError("synthetic WRITE_DAC denial")
    monkeypatch.setattr(DataPermissions, "check", denied)
    path = tmp_path / "private" / "index.sqlite3"
    with pytest.raises(PermissionError, match="Cannot secure Bridge data directory"):
        Database(path)
    assert not path.exists()


def test_rollback_journal_inherits_private_acl(tmp_path):
    store = Database(tmp_path / "private" / "index.sqlite3")
    with closing(sqlite3.connect(store.path)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        conn.execute("UPDATE sync_state SET status='journal'")
        journal = Path(str(store.path) + "-journal")
        assert journal.is_file()
        DataPermissions().check(journal)


def test_failed_migration_restores_dacls_before_return(tmp_path, monkeypatch):
    reader = sec.ConvertStringSidToSid("S-1-5-11")
    inherited = descriptor(tmp_path).GetSecurityDescriptorDacl()
    inherited.AddAccessAllowedAceEx(sec.ACL_REVISION, 3, nt.FILE_GENERIC_READ, reader)
    set_dacl(tmp_path, inherited)
    root = tmp_path / "legacy"
    root.mkdir()
    path = root / "index.sqlite3"
    path.touch()
    explicit = descriptor(path).GetSecurityDescriptorDacl()
    explicit.AddAccessAllowedAce(sec.ACL_REVISION, nt.FILE_GENERIC_READ, reader)
    set_dacl(path, explicit)
    original = acl_migration.maintain(path, "audit-acl")
    apply = acl_migration.set_dacl
    calls = 0

    def interrupt(handle, value):
        nonlocal calls
        calls += 1
        apply(handle, value)
        if calls == 2:
            raise PermissionError("synthetic failure after second DACL write")

    monkeypatch.setattr(acl_migration, "set_dacl", interrupt)
    with pytest.raises(RuntimeError, match="Original DACLs restored"):
        acl_migration.maintain(path, "repair-acl", apply=True)
    assert calls >= 3
    assert acl_migration.maintain(path, "audit-acl") == original


def test_linked_files_are_never_repaired(tmp_path):
    root = tmp_path / "legacy"
    root.mkdir()
    external = tmp_path / "other-app-file"
    external.touch()
    path = root / "index.sqlite3"
    os.link(external, path)
    before = acl_migration.sddl(descriptor(external), sec.DACL_SECURITY_INFORMATION)
    with pytest.raises(PermissionError, match="hard links"):
        acl_migration.maintain(path, "repair-acl", apply=True)
    assert acl_migration.sddl(descriptor(external), sec.DACL_SECURITY_INFORMATION) == before
    assert not list(tmp_path.glob("OneNoteBridge-ACL-*"))


def test_offline_repair_refuses_active_reader_before_saving_snapshot(tmp_path):
    root = tmp_path / "legacy"
    root.mkdir()
    path = root / "index.sqlite3"
    path.touch()
    before = acl_migration.maintain(path, "audit-acl")
    with path.open("rb"), pytest.raises(pywintypes.error) as busy:
        acl_migration.maintain(path, "repair-acl", apply=True)
    assert busy.value.winerror == 32
    assert acl_migration.maintain(path, "audit-acl") == before
    assert not list(tmp_path.glob("OneNoteBridge-ACL-*"))
