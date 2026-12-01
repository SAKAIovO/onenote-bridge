"""Admission and disposal of operation-bound XML snapshots."""
import codecs
import hashlib
import logging
import re
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pywintypes
import win32file

from .permissions import DataPermissions, check_location, open_object


def snapshot_bytes(xml):
    declaration = re.match(r"""\s*<\?xml\s+[^?]*encoding=["']([^"']+)["']""", xml, re.IGNORECASE)
    return xml.encode(declaration[1] if declaration else "utf-8")


def bound_path(path, folder, token):
    name = rf"[0-9]{{8}}T[0-9]{{6}}\.[0-9]{{6}}Z-{re.escape(token)}\.(xml|tmp)"
    if path.parent != folder or not re.fullmatch(name, path.name):
        raise PermissionError("Snapshot path does not match the operation and its backup directory.")


@contextmanager
def backup_directory(folder, *, create=False):
    permissions = DataPermissions()
    check_location(folder.parent)
    with open_object(folder.parent, True, read=True) as (root, _):
        permissions.verify_handle(root, True, root=True)
        if create:
            folder.mkdir(exist_ok=True)
        with open_object(folder, True, read=True) as (directory, _):
            permissions.verify_handle(directory, True)
            yield permissions


@contextmanager
def snapshot_handle(path, *, before_hash=None):
    with backup_directory(path.parent) as permissions, open_object(path, False, read=True) as (handle, _):
        permissions.verify_handle(handle, root=True)
        size = win32file.GetFileSize(handle)
        data = bytearray()
        while len(data) < size:
            _, chunk = win32file.ReadFile(handle, min(size - len(data), 1024 * 1024))
            if not chunk:
                raise ValueError("Incomplete snapshot read.")
            data.extend(chunk)
        if before_hash is not None and hashlib.sha256(data).hexdigest() != before_hash:
            raise ValueError("Snapshot SHA-256 mismatch.")
        yield decode_snapshot(data)


def decode_snapshot(data):
    for bom, encoding in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                          (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if data.startswith(bom):
            return data.decode(encoding)
    declared = re.match(br"""\s*<\?xml\s+[^?]*encoding=["']([^"']+)["']""", data, re.IGNORECASE)
    return data.decode(declared[1].decode("ascii") if declared else "utf-8")


class SnapshotRejected(PermissionError):
    """Local snapshot evidence failed admission. Never retry it as authorization."""


@contextmanager
def admitted_backup(audit, row, path):
    token = row["operation_id"]
    with ExitStack() as handles:
        try:
            bound_path(path, audit.store.path.parent / "backups", token)
            if (path.suffix != ".xml" or str(path) != row["backup"]
                    or not isinstance(row["before_hash"], str)):
                raise ValueError("Missing published snapshot evidence.")
            staged = audit.snapshot_path(token, "preparing")
            if staged is not None and staged.with_suffix(".xml") != path:
                raise ValueError("Published snapshot differs from staging record.")
            original = handles.enter_context(snapshot_handle(path, before_hash=row["before_hash"]))
        except (OSError, pywintypes.error, ValueError, LookupError) as exc:
            raise SnapshotRejected(str(exc)) from exc
        yield original


def discard_backup(path, token, audit, reason="snapshot publication failed"):
    folder = audit.store.path.parent / "backups" if audit else path.parent
    if audit:
        audit.cleanup_pending(token, reason)
    try:
        bound_path(path, folder, token)
        with backup_directory(folder):
            try:
                with open_object(path, False):
                    path.unlink()
            except (OSError, pywintypes.error) as exc:
                if getattr(exc, "winerror", None) != 2:
                    raise
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            else:
                raise OSError("Snapshot path still exists.")
    except (OSError, pywintypes.error) as exc:
        logging.getLogger(__name__).critical("XML backup cleanup failed for operation %s", token)
        failure = f"critical: backup cleanup failed ({type(exc).__name__}, winerror={getattr(exc, 'winerror', None)})"
        if audit:
            audit.backup_event(token, "critical_cleanup_failed", path, reason=f"{reason}; {failure}")
        raise RuntimeError(f"{failure}; operation {token}") from exc
    if audit:
        audit.backup_event(token, "removed", path, reason=reason)


def discard_startup_orphan(store, path, cause):
    from ..com.mutex import named_mutex
    from .audit import WriteAudit

    if not store.path.is_file() or path.suffix not in (".xml", ".tmp"):
        return False
    token = path.stem.rsplit("-", 1)[-1]
    if not re.fullmatch("[a-f0-9]{32}", token):
        return False
    bound_path(path, store.path.parent / "backups", token)
    audit = WriteAudit(store)
    with named_mutex(store.write_mutex, 0), store.connect() as db:
        if db.execute("PRAGMA user_version").fetchone()[0] != 2:
            return False
        row = audit.lookup(token)
        if row is None or row["result"] not in ("started", "unknown", "failed"):
            return False
        last = audit.last_backup_event(token, path)
        if last == "removed" or (row["result"] == "failed" and last != "critical_cleanup_failed"):
            return False
        staged = audit.snapshot_path(token, "preparing")
        published = audit.snapshot_path(token, "published")
        if path != published and (not staged or path not in (staged, staged.with_suffix(".xml"))):
            return False
        if row["backup"] and Path(row["backup"]) != path:
            return False
        discard_backup(path, token, audit, f"startup snapshot security rejected ({type(cause).__name__})")
        return True
