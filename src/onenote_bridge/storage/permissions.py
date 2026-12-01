"""Windows security descriptors for the dedicated Bridge data directory."""
import os
from contextlib import closing, contextmanager
from pathlib import Path

import ntsecuritycon as nt
import pywintypes
import win32api
import win32con
import win32file
import win32security as sec

SD_INFO = sec.OWNER_SECURITY_INFORMATION | sec.GROUP_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION
AUDIT_HINT = "Run 'onenote-bridge security repair-acl --dry-run' as the intended Bridge user."


def sddl(sd, flags=SD_INFO):
    return sec.ConvertSecurityDescriptorToStringSecurityDescriptor(sd, 1, flags)


def descriptor_from(text):
    return sec.ConvertStringSecurityDescriptorToSecurityDescriptor(text, 1)


def check_location(root):
    local = Path(os.environ["LOCALAPPDATA"]).absolute()
    if not root.is_absolute() or root in (Path(root.anchor), local, *local.parents) or ".." in root.parts:
        raise PermissionError("A dedicated Bridge data directory is required.")
    for parent in root.parents:
        if win32file.GetFileAttributes(str(parent)) & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError("A Bridge data directory cannot be reached through a reparse point.")


def create_directory(path, descriptor):
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = descriptor
    win32file.CreateDirectory(str(path), attrs)


@contextmanager
def open_object(path, directory, *, edit=False, read=False):
    # Pin the object while checking it. Migration requires offline files.
    access = nt.READ_CONTROL | (nt.WRITE_DAC if edit else 0)
    share = win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE
    if edit and not directory:
        # Security-only handles are exempt from Windows data sharing checks.
        access |= nt.FILE_READ_DATA
        share = 0
    elif read:
        access |= nt.FILE_READ_DATA
        share = (win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE if directory
                 else win32con.FILE_SHARE_READ)
    elif not edit and not directory:
        share |= win32con.FILE_SHARE_DELETE
    flags = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32con.FILE_FLAG_BACKUP_SEMANTICS
    with closing(win32file.CreateFile(str(path), access, share, None,
                                      win32con.OPEN_EXISTING, flags, None)) as handle:
        info = win32file.GetFileInformationByHandle(handle)
        if (info[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT
                or bool(info[0] & win32con.FILE_ATTRIBUTE_DIRECTORY) != directory
                or (not directory and info[7] != 1)):
            raise PermissionError("Unexpected object type, reparse point or multiple hard links.")
        yield handle, [info[4], info[8], info[9]]


def children(database):
    # Scope is the Bridge database family and flat recovery folder. Never walk other data.
    root = database.parent
    family = {database.name + suffix for suffix in ("", "-wal", "-shm", "-journal")}
    for child in sorted(root.iterdir()):
        if child.name in family:
            yield child, False
        elif child.name == "backups":
            yield child, True
            for item in sorted(child.iterdir()):
                if item.suffix.lower() not in (".xml", ".tmp", ".md"):
                    raise PermissionError("Unrecognized item in backups. Inspect the dedicated folder.")
                yield item, False
        else:
            raise PermissionError("Unrecognized item in the Bridge folder. Inspect its ownership and purpose.")


def entries(sd):
    acl = sd.GetSecurityDescriptorDacl()
    if acl is None:
        return None  # NULL DACL allows everyone.
    result = []
    for i in range(acl.GetAceCount()):
        (kind, flags), mask, *fields = acl.GetAce(i)
        sid = next((x for x in fields if isinstance(x, pywintypes.SIDType)), None)
        result.append({"type": kind, "flags": flags, "mask": mask,
                       "inherited": bool(flags & sec.INHERITED_ACE),
                       "inherit_files": bool(flags & sec.OBJECT_INHERIT_ACE),
                       "inherit_directories": bool(flags & sec.CONTAINER_INHERIT_ACE),
                       "sid": sec.ConvertSidToStringSid(sid) if sid is not None else None})
    return result


class DataPermissions:
    def __init__(self):
        with closing(sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)) as token:
            self.user = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
        self.trustees = {self.user, "S-1-5-18", "S-1-5-32-544"}

    def descriptor(self, directory, *, root=True):
        flags = ("OICI" if directory else "") + ("" if root else "ID")
        aces = "".join(f"(A;{flags};FA;;;{sid})" for sid in sorted(self.trustees))
        return descriptor_from(("D:P" if root else "D:AI") + aces)

    def inspect(self, sd, directory, root):
        owner = sec.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner())
        aces = entries(sd)
        protected = bool(sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED)
        current = {a["sid"] for a in (aces or []) if a["sid"] is not None}
        if aces is None:
            current = {"S-1-1-0"}
        inherit = sec.OBJECT_INHERIT_ACE | sec.CONTAINER_INHERIT_ACE if directory else 0
        matches = (aces is not None and current == self.trustees and (protected or not root)
                   and all(a["type"] == sec.ACCESS_ALLOWED_ACE_TYPE and a["mask"] == nt.FILE_ALL_ACCESS
                           and a["flags"] & ~sec.INHERITED_ACE == inherit for a in aces))
        return {"owner": owner, "trusted_owner": owner in self.trustees, "protected": protected,
                "current_sddl": sddl(sd), "aces": aces, "keep": sorted(current & self.trustees),
                "remove": sorted(current - self.trustees), "add": sorted(self.trustees - current),
                "expected_dacl": sddl(sd if matches else self.descriptor(directory, root=root),
                                      sec.DACL_SECURITY_INFORMATION),
                "dacl_matches": matches}

    def verify_handle(self, handle, directory=False, *, root=False):
        result = self.inspect(sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, SD_INFO), directory, root)
        if not result["trusted_owner"] or not result["dacl_matches"]:
            raise PermissionError("Existing storage requires an offline ACL review.")

    def new_file(self, path):
        attrs = pywintypes.SECURITY_ATTRIBUTES()
        attrs.SECURITY_DESCRIPTOR = self.descriptor(False)
        return win32file.CreateFile(str(path), win32con.GENERIC_WRITE | nt.READ_CONTROL, 0, attrs,
                                    win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)

    def check(self, path, directory=False, *, root=False):
        with open_object(path, directory) as (handle, _):
            self.verify_handle(handle, directory, root=root)

    def prepare(self, database, on_rejected_snapshot=None):
        root = database.parent
        check_location(root)
        try:
            create_directory(root, self.descriptor(True))
        except pywintypes.error as exc:
            if exc.winerror != 183:  # ERROR_ALREADY_EXISTS
                raise
        self.check(root, True, root=True)
        snapshots = []
        for path, directory in children(database):
            if path.parent == root / "backups":
                snapshots.append(path)
                continue
            try:
                self.check(path, directory)
            except pywintypes.error as exc:
                if exc.winerror != 2 or path.name not in {database.name + s for s in ("-wal", "-shm", "-journal")}:
                    raise
        # Only consult an existing journal after the database family and both directories pass.
        for path in snapshots:
            try:
                self.check(path)
            except (OSError, pywintypes.error) as exc:
                if not on_rejected_snapshot or not on_rejected_snapshot(path, exc):
                    raise


def secure_storage(path: Path, on_rejected_snapshot=None):
    try:
        DataPermissions().prepare(path, on_rejected_snapshot)
    except (OSError, pywintypes.error) as exc:
        raise PermissionError(f"Cannot secure Bridge data directory. {AUDIT_HINT}") from exc
