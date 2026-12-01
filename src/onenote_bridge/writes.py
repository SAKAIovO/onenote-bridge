"""Preview and commit plain-text changes through the shared STA dispatcher."""
import json
import os
import re
from contextlib import closing
from dataclasses import astuple, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

import win32file

from .com.client import OneNoteError, PageConflict
from .com.dispatcher import Dispatcher
from .com.mutex import named_mutex
from .models import Q, hierarchy
from .parser.write_xml import (
    PageIdentityError,
    change_xml,
    identifier,
    outline_text,
    page_root,
    plain_text,
    same_body,
)
from .storage.audit import WriteAudit, claims_success, intent_hash, success_status
from .storage.database import Database
from .storage.snapshots import (
    admitted_backup,
    backup_directory,
    discard_backup,
    snapshot_bytes,
    snapshot_handle,
)
from .storage.sync import digest


def writes_enabled() -> bool:
    return os.getenv("ONENOTE_WRITE_ENABLED", "0") == "1"


@dataclass(frozen=True)
class Change:
    operation: str
    target: str
    body: str
    title: str | None = None
    notebook_id: str | None = None


MANUAL_TITLE = {
    "title_action": "skipped", "title_status": "manual_required", "title_applied": False,
    "title_update_atomic": False, "action_required": "Name the page manually in OneNote if needed.",
}


def backup_page(folder: Path, xml: str, operation_id: str, audit=None) -> Path:
    raw = snapshot_bytes(xml)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = folder / f"{stamp}-{operation_id}.xml"
    partial = path.with_suffix(".tmp")
    created = False
    try:
        with backup_directory(folder, create=True) as permissions:
            if audit:
                audit.backup_event(operation_id, "preparing", partial)
            with closing(permissions.new_file(partial)) as handle:
                created = True
                permissions.verify_handle(handle, root=True)
                _, written = win32file.WriteFile(handle, raw)
                if written != len(raw):
                    raise OSError("Incomplete backup write.")
                win32file.FlushFileBuffers(handle)
            partial.rename(path)
    except Exception as exc:
        if created:
            discard_backup(partial, operation_id, audit)
        raise RuntimeError("Page backup failed. No page update was sent.") from exc
    return path


def scope_rejected(error):
    # Preserve an explicit denial or identity failure even if a later call could succeed.
    return isinstance(error, (PermissionError, PageIdentityError)) or (
        isinstance(error, OneNoteError) and error.hresult in {
            0x80070005,  # E_ACCESSDENIED
            0x80042004, 0x80042005, 0x80042012, 0x80042014, 0x80042015,  # target missing
            0x8004201B, 0x8004201C,  # encrypted and locked, disabled by policy
        })


def read_backup(path: Path) -> str:
    with snapshot_handle(path) as original:
        return original


def snapshot_error(exc):
    if isinstance(exc, OneNoteError):
        return f"OneNote access check 0x{exc.hresult:08X}"
    if isinstance(exc, (PermissionError, PageIdentityError, ValueError)):
        return str(exc)
    return type(exc).__name__


def check_empty_body(page):
    blank_parts = {Q + tag for tag in ("Title", "QuickStyleDef", "TagDef", "PageSettings")}
    if any(node.tag not in blank_parts for node in page):
        raise ValueError("Conflict: New page already contains user content.")


def verify_update(original, updated, page_id, request, token):
    before, after = page_root(original, page_id), page_root(updated, page_id)
    previous = {o.get("objectID") for o in before.findall(Q + "Outline")}
    added = [o for o in after.findall(Q + "Outline") if o.get("objectID") not in previous]
    marker = f"{Q}Meta[@name='OneNoteBridgeOperation'][@content='{token}']"
    if (len(added) != 1 or added[0].find(marker) is None
            or outline_text(added[0]) != request.body):
        raise RuntimeError("Conflict: OneNote read-back did not match the submitted outline.")
    after.remove(added[0])
    if not same_body(before, after, creating=request.operation == "create"):
        raise RuntimeError("Conflict: Existing page objects changed during the update.")
    return after


class WriteService:
    def __init__(self, store: Database, dispatcher: Dispatcher) -> None:
        self.store = store
        self.dispatcher = dispatcher
        self.audit = WriteAudit(store)
        self.audit.recover()

    def create_page(self, section_id: str, title: str | None = None, body: str = "", *,
                    notebook_id: str | None = None, dry_run: bool = True, confirm: bool = False,
                    preview_id: str | None = None) -> dict:
        if title is not None:
            title = plain_text(title, "title", 255)
            if "\n" in title:
                raise ValueError("Page title must be a single line.")
        request = Change("create", identifier(section_id, "section_id"),
                         plain_text(body, "body", 50000), title,
                         identifier(notebook_id, "notebook_id") if notebook_id is not None else None)
        return self._run(request, dry_run, confirm, preview_id)

    def append_page(self, page_id: str, body: str, *, dry_run: bool = True, confirm: bool = False,
                    preview_id: str | None = None) -> dict:
        request = Change("append", identifier(page_id, "page_id"), plain_text(body, "body", 50000))
        return self._run(request, dry_run, confirm, preview_id)

    def _run(self, request: Change, dry_run: bool, confirm: bool, preview_id: str | None) -> dict:
        if dry_run is not True:
            if not writes_enabled():
                raise PermissionError("Writing is disabled. Set ONENOTE_WRITE_ENABLED=1.")
            if confirm is not True:
                raise PermissionError("Explicit confirmation is required.")
            if not preview_id or not re.fullmatch(r"[a-f0-9]{32}", preview_id):
                raise ValueError("A valid preview_id from a dry run is required.")
        elif confirm or preview_id is not None:
            raise ValueError("To submit a preview, set dry_run=false and confirm=true.")

        fingerprint = digest(json.dumps(astuple(request), ensure_ascii=False))
        if dry_run:
            return self.dispatcher.call(lambda app: self._preview(app, request, fingerprint))

        token = preview_id
        owner = "submit_" + uuid4().hex
        with named_mutex(self.audit.owner_lock(owner), 0):
            existing = self.audit.reserve(token, request, fingerprint, owner,
                                          MANUAL_TITLE if request.operation == "create" else None)
            if existing is not None:
                state = self.audit.state(existing)
                if state in {"executing", "pending"}:
                    return {"operation_id": token, "state": state, "verified": False}
                if state == "legacy_unresolved":
                    raise ValueError("Legacy operation has insufficient evidence. Manual review required.")
                if existing["result"] == "pending":
                    return self.audit.status(token)
                if existing["result"] == "manually_resolved":
                    raise ValueError("This operation was manually resolved. Its ID is permanently spent.")

            def execute(app):
                with named_mutex(self.store.write_mutex, 15000), named_mutex(self.audit.owner_lock(token), 0):
                    if existing:
                        row = self.audit.lookup(token)
                        if claims_success(row):
                            status = success_status(row)
                            if status["state"] == "outcome_unknown":
                                return {"operation_id": token, **status}
                        if row["result"] in ("unknown", "started", "failed"):
                            staged = self.audit.snapshot_path(token, "preparing")
                            published = self.audit.snapshot_path(token, "published")
                            if published or staged or row["backup"]:
                                path = published or (staged.with_suffix(".xml") if staged else Path(row["backup"]))
                                recovered = self._recover_snapshot(app, request, token, row, staged, path)
                                if recovered is not None:
                                    return recovered
                        tree, _, details = self._target(app, request)
                        if row["notebook_id"] and details["notebook_id"] != row["notebook_id"]:
                            raise PermissionError("Operation target moved. Manual review required.")
                        if row["page_id"]:
                            meta = tree.require_page(row["page_id"])
                            if (meta["section_id"] != row["section_id"]
                                    or meta["notebook_id"] != details["notebook_id"]):
                                raise PermissionError("Operation target moved. Manual review required.")
                        return self._resume(app, request, token, row, details, tree)
                    self.audit.start(token)
                    return self._execute(app, request, fingerprint, token)

            try:
                return self.dispatcher.call(execute)
            except BaseException:
                if existing is None:
                    self.audit.fail_pending(token)
                raise

    def _record(self, token, **fields):
        self.audit.record(token, **fields)

    @staticmethod
    def _target(app, request):
        try:
            tree = hierarchy(app.hierarchy())
        except ET.ParseError as exc:
            raise ValueError("Invalid OneNote hierarchy XML.") from exc
        target = request.target
        if request.operation == "create":
            section = next((s for s in tree.sections if s["section_id"] == target
                            and s["kind"] == "Section"), None)
            if not section or (request.notebook_id and section["notebook_id"] != request.notebook_id):
                raise ValueError("Target section does not exist in the specified notebook.")
            section_id = target
            details = {"section_id": target, "notebook_id": section["notebook_id"],
                       "section_name": section["name"]}
        else:
            meta = tree.require_page(target)
            section_id = meta["section_id"]
            details = {"page_id": target, "section_id": section_id, "notebook_id": meta["notebook_id"]}

        return tree, section_id, details

    def _snapshot(self, app, request):
        tree, section_id, details = self._target(app, request)
        original = page = None
        if request.operation == "append":
            original = app.page(request.target, binary=True)
            page = page_root(original, request.target)
            revision = digest(original)
            details["last_modified"] = page.attrib["lastModifiedTime"]
        else:
            revision = details["notebook_id"]
        return tree, section_id, details, original, page, revision

    def _preview(self, app, request, fingerprint):
        _, section_id, details, _, page, revision = self._snapshot(app, request)
        change_xml(request.target, request.body, page, None)
        if page is not None:
            self._check_page(app, request.target, section_id, details["notebook_id"])
        token = uuid4().hex
        self.audit.preview(token, fingerprint, revision, details["notebook_id"], section_id)
        if request.operation == "create":
            details.update(MANUAL_TITLE, suggested_title=request.title)
        return {**details, "operation": request.operation, "dry_run": True, "preview_id": token,
                "title": None if page is None else page.get("name", ""),
                "body": request.body, "added_characters": len(request.body)}

    @staticmethod
    def _check_page(app, page_id, section_id, notebook_id):
        meta = hierarchy(app.hierarchy()).require_page(page_id)
        if meta["section_id"] != section_id or meta["notebook_id"] != notebook_id:
            raise PermissionError("Operation target moved. Manual review required.")
        return meta

    def _read_authorized_page(self, app, row):
        pid = row["page_id"]
        self._check_page(app, pid, row["section_id"], row["notebook_id"])
        updated = app.page(pid, binary=True)
        page_root(updated, pid)
        self._check_page(app, pid, row["section_id"], row["notebook_id"])
        return updated

    def _reconcile(self, app, request, token, row, path):
        updated = self._read_authorized_page(app, row)
        _, _, details = self._target(app, request)
        if (details["section_id"], details["notebook_id"]) != (row["section_id"], row["notebook_id"]):
            raise PermissionError("Operation target moved during recovery.")
        with admitted_backup(self.audit, row, path) as original:
            return self._success(app, request, token, details, row["page_id"], path, original,
                                 updated, reconciled=True)

    def _dispose_snapshot(self, app, row, path, fields, reason, *, may_retain=False):
        if may_retain:
            try:
                self._read_authorized_page(app, row)
            except Exception as exc:  # noqa: BLE001 - admission must establish every independent fact
                reason += "; " + snapshot_error(exc)
            else:
                fields["retained_backup"] = path
                fields["error_message"] = reason
                return
        try:
            discard_backup(path, row["operation_id"], self.audit, reason)
        except RuntimeError as exc:
            reason += "; " + str(exc)
        fields["error_message"] = reason

    def _execute(self, app, request, fingerprint, token):
        try:
            tree, section_id, details, original, page, revision = self._snapshot(app, request)
            bound = intent_hash(fingerprint, details["notebook_id"], section_id, revision)
            if self.audit.lookup(token)["intent_hash"] != bound:
                raise ValueError("Preview target changed. Preview again.")
            delta = change_xml(request.target, request.body, page, token)
            prior = ([p["page_id"] for p in tree.pages if p["section_id"] == section_id]
                     if page is None else None)
            page_id = request.target if page is not None else None
            self._record(token, phase="reserved", prior_ids=json.dumps(prior) if prior is not None else None,
                         before_hash=revision if page_id else None)
        except Exception:
            self._record(token, result="failed", error_message="preparing operation")
            raise
        return self._apply(app, token, request, details, section_id, prior, page_id, original, page, delta)

    def _apply(self, app, token, request, details, section_id, prior, page_id, original, page, delta):
        backup = None
        phase = "reserved"
        stage = "preparing operation"
        try:
            if page is None:
                stage = "checking creation scope"
                _, _, live = self._target(app, request)
                if live["notebook_id"] != details["notebook_id"]:
                    raise PermissionError("Creation target moved. Manual review required.")
                stage = "creating page"
                self._record(token, phase="creating")
                phase = "creating"
                allocated = identifier(app.create(section_id), "new page ID")
                if allocated in prior:
                    raise ValueError("Conflict: OneNote returned an existing page ID. Inspect the section.")
                page_id = allocated
                self._record(token, page_id=page_id, phase="allocated")
                phase = "allocated"
                stage = "reading newly created page"
                self._check_page(app, page_id, section_id, details["notebook_id"])
                original = app.page(page_id, binary=True)
                page = page_root(original, page_id)
                check_empty_body(page)
                delta = change_xml(page_id, request.body, page, token)
            stage = "authorizing XML backup"
            self._check_page(app, page_id, section_id, details["notebook_id"])
            stage = "backing up page"
            backup = backup_page(self.store.path.parent / "backups", original, token, self.audit)
            self.audit.prepared(page_id, token, original, backup)
            stage = "rechecking page after backup"
            # Record the uncertain boundary before the final live check to minimize the
            # interval between the check and UpdatePageContent (which accepts only a DATE).
            self._record(token, phase="updating")
            self._check_page(app, page_id, section_id, details["notebook_id"])
            current = app.page(page_id, binary=True)
            if request.operation == "create":
                changed = not same_body(page, page_root(current, page_id), creating=True)
            else:
                changed = current != original
            if changed:
                raise ValueError("Conflict: Page changed after backup. No update was sent.")
            self._check_page(app, page_id, section_id, details["notebook_id"])
            stage = "submitting page update"
            phase = "updating"
            if request.operation == "create":
                app.update(delta, page.attrib["lastModifiedTime"], expected_xml=original)
            else:
                app.update(delta, page.attrib["lastModifiedTime"])
            stage = "verifying submitted update"
            updated = app.page(page_id, binary=True)
            return self._success(app, request, token, details, page_id, backup, original, updated)
        except Exception as exc:
            access_error = exc
            if phase == "updating" and not isinstance(exc, PageConflict):
                rejected = (isinstance(exc, OneNoteError) and stage == "submitting page update"
                            and exc.hresult in {0x80042001, 0x80042010})
                state = "failed" if rejected else "unknown"
                if stage == "submitting page update" and not scope_rejected(exc):
                    # Even a raised COM call can have applied the change.
                    try:
                        return self._reconcile(app, request, token, self.audit.lookup(token), backup)
                    except Exception as read_error:  # noqa: BLE001 - every unconfirmed write needs an audit
                        access_error = read_error
                        exc.add_note(f"Read-back unavailable: {type(read_error).__name__}")
            else:
                state = "unknown" if phase == "creating" else "failed"
            fields = {"result": state, "error_message": stage}
            if backup:
                self._dispose_snapshot(app, self.audit.lookup(token), backup, fields,
                                       stage + "; " + snapshot_error(access_error) if state == "unknown" else stage,
                                       may_retain=phase == "updating" and state == "unknown"
                                       and not scope_rejected(access_error))
            if page_id:
                fields["page_id"] = page_id
            if phase == "creating" and page_id:
                fields["phase"] = "allocated"
            if phase == "creating" and not page_id:
                fields["candidate_ids"] = self._candidates(app, section_id, prior)
            if page_id and request.operation == "create":
                error_code = f"0x{exc.hresult:08X}" if isinstance(exc, OneNoteError) else None
                return self._incomplete_create(request, token, page_id, fields, error_code)
            self._record(token, **fields)
            detail = f"{state} while {stage}: {exc}. Operation {token}."
            if page_id:
                detail += f" Inspect page {page_id}."
            raise RuntimeError(detail + " Check OneNote before any further write.") from exc

    @staticmethod
    def _candidates(app, section_id, prior):
        try:
            tree = hierarchy(app.hierarchy())
            if not any(s["section_id"] == section_id for s in tree.sections):
                return None
            current = {p["page_id"] for p in tree.pages if p["section_id"] == section_id}
            return json.dumps(sorted(current.difference(prior)))
        except Exception:  # noqa: BLE001 - candidate enumeration is best effort
            return None

    def _incomplete_create(self, request, token, page_id, fields, error_code=None):
        content = "unknown" if fields["result"] == "unknown" else "not_written"
        receipt = {**MANUAL_TITLE, "operation": "create", "dry_run": False, "operation_id": token,
                   "status": "partial_success", "section_id": request.target,
                   "page_id": page_id, "page_created": True,
                   "content_status": content, "verified": False, "verification_scope": None,
                   "concurrency_guarantee": "none", "error_stage": fields["error_message"],
                   "action_required": "Inspect the page and its body in OneNote before any further write. "
                                      "Name the page manually if needed."}
        if error_code:
            receipt["error_code"] = error_code
        self._record(token, receipt=json.dumps(receipt), **fields)
        return {**receipt, "suggested_title": request.title}

    def _success(self, app, request, token, details, page_id, backup, original, updated, *, reconciled=False):
        page = verify_update(original, updated, page_id, request, token)
        target = self._check_page(app, page_id, details["section_id"], details["notebook_id"])
        receipt = {"operation": request.operation, "dry_run": False, "page_id": page_id,
                   "last_modified": page.attrib["lastModifiedTime"], "backup": str(backup),
                   "operation_id": token, "verified": True, "verification_scope": "body",
                   "content_status": "written", "concurrency_guarantee": "none",
                   "title_action": "skipped", "title_applied": False}
        if request.operation == "create":
            receipt.update(MANUAL_TITLE, status="partial_success", page_created=True)
            details = {**details, "suggested_title": request.title}
        self._record(token, after_hash=digest(updated), result="succeeded", error_message=None,
                     phase="reconciled" if reconciled else "body_verified", receipt=json.dumps(receipt))
        return {**details, **receipt, "title": target["title"]}

    def _recover_snapshot(self, app, request, token, row, staged, path):
        last = self.audit.last_backup_event(token, path)
        reason = row["error_message"] or ("interrupted at " + row["phase"])
        pending = reason.startswith("snapshot cleanup pending: ")
        reason = reason.removeprefix("snapshot cleanup pending: ")
        if (row["result"] == "failed" and not pending and last != "critical_cleanup_failed"
                and (not staged or self.audit.last_backup_event(token, staged) != "critical_cleanup_failed")):
            return None  # A terminal failure already has its disposition.
        pid = row["page_id"]
        pre_update = row["phase"] in ("queued", "preflight", "reserved", "allocated", "prepared")
        state = "failed" if pre_update or row["result"] == "failed" else "unknown"
        fields = {"result": state, "error_message": reason}
        try:
            policy = json.loads(row["receipt"] or "{}")
        except (TypeError, ValueError, RecursionError):
            policy = None
        fallback = request.operation == "create" and isinstance(policy, dict) and policy.get("title_action") == "skipped"
        if not row["backup"] and staged and self.audit.last_backup_event(token, staged) != "removed":
            # The preparing event precedes both the staging write and the rename.
            self._dispose_snapshot(app, row, staged, fields, reason)
        if last != "removed":
            may_retain = False
            if (state == "unknown" and row["phase"] == "updating" and not pending and last != "critical_cleanup_failed"
                    and (request.operation == "append" or fallback)):
                try:
                    return self._reconcile(app, request, token, row, path)
                except Exception as exc:  # noqa: BLE001 - reads, evidence checks and commits can fail
                    reason = "recovery: " + snapshot_error(exc)
                    may_retain = not scope_rejected(exc)
            if "critical: backup cleanup failed" in fields["error_message"]:
                reason = fields["error_message"]
            self._dispose_snapshot(app, row, path, fields, reason, may_retain=may_retain)
        if row["result"] == "failed":
            return None
        if fallback and pid:
            if policy.get("content_status") == "unknown" and state == "unknown":
                self._record(token, **fields)
                return {**policy, "suggested_title": request.title}
            return self._incomplete_create(request, token, pid, fields)
        self._record(token, **fields)
        raise ValueError(f"Preview already used. Operation {token}: {state}. Manual review required. "
                         + fields["error_message"])

    def _resume(self, app, request, token, row, details, tree):
        pid = row["page_id"]
        receipt = json.loads(row["receipt"] or "{}")
        create = request.operation == "create"
        fallback = create and receipt.get("title_action") == "skipped"
        if create:
            details = {**details, "suggested_title": request.title}
        if row["result"] == "manually_resolved":
            raise ValueError("Operation was manually resolved. Its ID is permanently spent.")
        if row["result"] == "succeeded":
            if create and not fallback:
                receipt.update(status="historical_result", title_action="legacy_auto_write",
                               title_status="legacy_unverified", title_applied=None,
                               verification_scope="legacy_readback", concurrency_guarantee="none")
            return {**details, **receipt, "title": tree.require_page(pid)["title"]}
        if row["result"] == "failed":
            if fallback and receipt.get("page_created"):
                return {**receipt, "suggested_title": request.title}
            raise ValueError(f"Preview already used. Operation {token} failed while {row['error_message']}. "
                             f"Inspect page {pid} before any further write.")
        if fallback and receipt.get("content_status") == "unknown":
            return {**receipt, "suggested_title": request.title}
        if row["phase"] in {"queued", "preflight", "reserved", "allocated", "prepared"}:
            state = "failed"  # No page update could have been sent at these boundaries.
        else:
            state = "unknown"
        fields = {"result": state, "error_message": "interrupted at " + row["phase"]}
        if fallback and pid:
            return self._incomplete_create(request, token, pid, fields)
        if not pid and row["prior_ids"]:
            fields["candidate_ids"] = self._candidates(app, row["section_id"], json.loads(row["prior_ids"]))
        self._record(token, **fields)
        raise ValueError(f"Preview already used. Operation {token}: {state}. Inspect section "
                         f"{row['section_id']}, page {pid}, and the audit. Manual review required.")
