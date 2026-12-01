"""Offline ACL maintenance. Never opens SQLite or connects to OneNote."""
import json
import os
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID, uuid4

import pywintypes
import win32security as sec

from ..com.mutex import named_mutex
from .database import storage_mutexes
from .permissions import (
    SD_INFO,
    DataPermissions,
    check_location,
    children,
    create_directory,
    descriptor_from,
    open_object,
    sddl,
)

SE_DACL_AUTO_INHERIT_REQ = 0x0100  # WinNT.h


def dacl(handle):
    return sddl(sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION),
                sec.DACL_SECURITY_INFORMATION)


def set_dacl(handle, value):
    sd = descriptor_from(value)
    protected = sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
    flag = sec.PROTECTED_DACL_SECURITY_INFORMATION if protected else sec.UNPROTECTED_DACL_SECURITY_INFORMATION
    expected = sddl(sd, sec.DACL_SECURITY_INFORMATION)
    if sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_AUTO_INHERITED:
        # NTFS retains AUTO_INHERITED on a direct handle update when both bits are set.
        sd.SetSecurityDescriptorControl(SE_DACL_AUTO_INHERIT_REQ, SE_DACL_AUTO_INHERIT_REQ)
    sec.SetKernelObjectSecurity(handle, sec.DACL_SECURITY_INFORMATION | flag, sd)
    if dacl(handle) != expected:
        raise PermissionError("Windows did not retain the requested DACL and inheritance flags.")


def account_name(sid):
    try:
        name, domain, _ = sec.LookupAccountSid(None, sec.ConvertStringSidToSid(sid))
        return f"{domain}\\{name}" if domain else name
    except pywintypes.error:
        return None  # Preserve the SID even when a removed/domain account cannot be resolved.


def snapshot_path(root, backup_id):
    # The CLI accepts an ID, never a caller-supplied filesystem path.
    if UUID(backup_id).hex != backup_id:
        raise ValueError("Use the 32-character backup ID.")
    return root.parent / ("OneNoteBridge-ACL-" + backup_id) / "acl.json"


def save_snapshot(root, report, policy):
    backup_id = uuid4().hex
    path = snapshot_path(root, backup_id)
    create_directory(path.parent, policy.descriptor(True))
    policy.check(path.parent, True, root=True)
    with path.open("x", encoding="utf-8") as f:
        policy.check(path)
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    return backup_id


def read_snapshot(root, backup_id, policy):
    path = snapshot_path(root, backup_id)
    policy.check(path.parent, True, root=True)
    policy.check(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["directory"] != str(root) or data["runtime_sid"] != policy.user:
        raise PermissionError("The backup belongs to a different data directory or identity.")
    return {obj["relative_path"]: obj for obj in data["objects"]}


def maintain(database: Path, action: str, *, apply=False, backup_id=None):
    root = database.parent
    check_location(root)
    policy = DataPermissions()
    report = {"action": action, "apply": apply, "directory": str(root), "runtime_sid": policy.user,
              "allowed": sorted(policy.trustees),
              "new_directory_dacl": sddl(policy.descriptor(True), sec.DACL_SECURITY_INFORMATION),
              "mcp_impact": "Same unrestricted runtime user retains access. Verify any other launch token before repair.",
              "cli_impact": "Same unrestricted runtime user retains access. Other or restricted tokens may lose access.",
              "objects": []}
    with ExitStack() as stack:
        if apply:
            for name in storage_mutexes(database):
                stack.enter_context(named_mutex(name, 15000))
        handles = {}
        def inspect(path, directory):
            handle, identity = stack.enter_context(open_object(path, directory, edit=apply))
            key = str(path.relative_to(root))
            handles[key] = handle
            sd = sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, SD_INFO)
            obj = policy.inspect(sd, directory, path == root)
            report["objects"].append({"relative_path": key, "file_id": identity, **obj})

        try:
            inspect(root, True)
        except pywintypes.error as exc:
            if not apply and exc.winerror in (2, 3):
                return {**report, "status": "absent"}
            raise
        for path, directory in children(database):
            inspect(path, directory)
        objects = report["objects"]
        principals = set(policy.trustees)
        for obj in objects:
            principals.update(obj["remove"])
            principals.add(obj["owner"])
        report["principals"] = {sid: account_name(sid) for sid in sorted(principals)}
        trusted = all(obj["trusted_owner"] for obj in objects)
        matches = all(obj["dacl_matches"] for obj in objects)
        report["status"] = "untrusted_owner" if not trusted else ("compliant" if matches else "repair_needed")
        if action == "repair-acl" and backup_id is not None:
            saved = read_snapshot(root, backup_id, policy)
            if saved != {obj["relative_path"]: obj for obj in objects}:
                raise PermissionError("Offline inventory or descriptor changed since the approved snapshot.")
        if not apply:
            return report
        if not trusted:
            raise PermissionError("Verify the owner with the maintainer before any migration.")
        if action == "restore-acl":
            saved = read_snapshot(root, backup_id, policy)
            if set(saved) != set(handles):
                raise PermissionError("Inventory changed since backup. Offline manual review required.")
            desired = {}
            for obj in objects:
                key = obj["relative_path"]
                original = saved[key]
                if (original["file_id"] != obj["file_id"] or original["owner"] != obj["owner"]):
                    raise PermissionError("File identity or owner changed since backup.")
                desired[key] = sddl(descriptor_from(original["current_sddl"]), sec.DACL_SECURITY_INFORMATION)
        elif action == "repair-acl":
            if matches:
                return report
            desired = {obj["relative_path"]: obj["expected_dacl"] for obj in objects}
        else:
            raise ValueError("Only an explicit repair or restore can change ACLs.")

        # Windows may recompute a child's inherited ACEs when its parent changes.
        # Capture and compare *all* originals before editing the first directory.
        originals = {obj["relative_path"]: sddl(descriptor_from(obj["current_sddl"]),
                                                sec.DACL_SECURITY_INFORMATION) for obj in objects}
        if any(dacl(handles[key]) != value for key, value in originals.items()):
            raise PermissionError("ACL changed during offline migration.")
        recovery_id = backup_id if action == "repair-acl" and backup_id else save_snapshot(root, report, policy)
        try:
            for key, handle in handles.items():
                if dacl(handle) != desired[key]:
                    set_dacl(handle, desired[key])
            if any(dacl(handles[key]) != value for key, value in desired.items()):
                raise PermissionError("Final DACL verification failed.")
            names = {str(path.relative_to(root)) for path, _ in children(database)}
            if names != set(handles) - {"."}:
                raise PermissionError("Storage inventory changed during offline migration.")
        except Exception as exc:
            failed = []
            for key, original in originals.items():  # Parent first, then its children.
                try:
                    if dacl(handles[key]) != original:
                        set_dacl(handles[key], original)
                except (OSError, pywintypes.error):
                    failed.append(key)
            detail = f"Rollback incomplete for {failed}" if failed else "Original DACLs restored"
            raise RuntimeError(f"{detail}. ACL backup ID {recovery_id}. Keep Bridge offline.") from exc
        return {"action": action, "directory": str(root), "apply": True,
                "status": "restored" if action == "restore-acl" else "repaired",
                "backup_id": recovery_id,
                "changed": sum(desired[key] != value for key, value in originals.items())}
