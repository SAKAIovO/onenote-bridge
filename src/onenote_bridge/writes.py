"""Preview and commit plain-text changes through the shared STA dispatcher."""
import json
import os
import re
import sqlite3
from dataclasses import astuple, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from .com.dispatcher import Dispatcher
from .models import Q, hierarchy
from .parser.onenote_xml import inline, parse_page
from .parser.write_xml import change_xml, identifier, outline_text, page_root, plain_text
from .storage.database import Database
from .storage.sync import digest, now


def writes_enabled() -> bool:
    return os.getenv("ONENOTE_WRITE_ENABLED", "0") == "1"


@dataclass(frozen=True)
class Change:
    operation: str
    target: str
    body: str
    title: str | None = None
    notebook_id: str | None = None


def backup_page(folder: Path, xml: str, operation_id: str) -> Path:
    # The unmodified XML contains the Page ID. Preserve its declared byte encoding.
    declaration = re.match(r"""\s*<\?xml\s+[^?]*encoding=["']([^"']+)["']""", xml, re.IGNORECASE)
    encoding = declaration[1] if declaration else "utf-8"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    path = folder / f"{stamp}-{operation_id}.xml"
    partial = path.with_suffix(".tmp")
    try:
        raw = xml.encode(encoding)
        folder.mkdir(parents=True, exist_ok=True)
        with partial.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        partial.rename(path)
    except (OSError, LookupError, UnicodeError) as exc:
        raise RuntimeError("Page backup failed. No page update was sent.") from exc
    return path


def existing_objects(page: ET.Element) -> list[bytes]:
    """Content-bearing page objects; Office maintains style definitions separately."""
    return [ET.tostring(obj) for obj in page if obj.tag == Q + "Title" or "objectID" in obj.attrib]


class WriteService:
    def __init__(self, store: Database, dispatcher: Dispatcher) -> None:
        self.store = store
        self.dispatcher = dispatcher

    def create_page(self, section_id: str, title: str, body: str, *, notebook_id: str | None = None,
                    dry_run: bool = True, confirm: bool = False, preview_id: str | None = None) -> dict:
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
        return self.dispatcher.call(lambda app: self._execute(app, request, dry_run, preview_id))

    def _execute(self, app, request: Change, dry_run: bool, preview_id: str | None) -> dict:
        target = request.target
        original = page = None
        if request.operation == "create":
            sections = hierarchy(app.hierarchy("", 3)).sections
            section = next((s for s in sections if s["section_id"] == target and s["kind"] == "Section"), None)
            if section is None or (request.notebook_id and section["notebook_id"] != request.notebook_id):
                raise ValueError("Target section does not exist in the specified notebook.")
            revision = section["notebook_id"]
            details = {"section_id": target, "notebook_id": revision, "section_name": section["name"]}
        else:
            original = app.page(target, binary=True)
            page = page_root(original, target)
            revision = digest(original)
            details = {"page_id": target, "last_modified": page.attrib["lastModifiedTime"]}
        delta = change_xml(target if page is not None else "preview", request.body, request.title, page)
        fingerprint = digest(json.dumps(astuple(request), ensure_ascii=False))
        if dry_run:
            token = uuid4().hex
            with self.store.connect() as db:
                db.execute("DELETE FROM write_previews WHERE expires_at <= unixepoch()")
                db.execute("INSERT INTO write_previews VALUES(?,?,?,unixepoch()+900)",
                           (token, fingerprint, revision))
            return {**details, "operation": request.operation, "dry_run": True, "preview_id": token,
                    "title": request.title if page is None else page.get("name", ""),
                    "body": request.body, "added_characters": len(request.body)}
        # Reserve once before the first mutating COM call, including across CLI/MCP processes.
        with self.store.connect() as db:
            taken = db.execute(
                "DELETE FROM write_previews WHERE preview_id=? AND request_hash=? AND revision=? "
                "AND expires_at > unixepoch()", (preview_id, fingerprint, revision))
            if not taken.rowcount:
                raise ValueError("Preview expired, already used, or the request or target changed. Preview again.")
            db.execute("INSERT INTO write_audit(operation_id,operation_type,page_id,timestamp,"
                       "before_hash,result) VALUES(?,?,?,?,?,?)",
                       (preview_id, request.operation, target if page is not None else None, now(),
                        revision if page is not None else None, "started"))
        page_id = target if page is not None else None
        backup = None
        stage = "creating page"
        try:
            if page is None:
                page_id = identifier(app.create(target), "new page ID")
                stage = "reading newly created page"
                original = app.page(page_id, binary=True)
                page = page_root(original, page_id)
                if any("".join(inline(t.text or "").plain).strip()
                       for t in page.findall(f"{Q}Title//{Q}T")) or page.find(Q + "Outline") is not None:
                    raise ValueError("New page already contains user content.")
                delta = change_xml(page_id, request.body, request.title, page)
            stage = "backing up page"
            backup = backup_page(self.store.path.parent / "backups", original, preview_id)
            # Office may keep the same page timestamp across changes. Account for writes
            # during backup as well as edits between preview and commit.
            with self.store.connect() as db:
                db.execute("INSERT OR REPLACE INTO dirty_pages VALUES(?,?)", (page_id, preview_id))
            stage = "rechecking page after backup"
            if app.page(page_id, binary=True) != original:
                raise ValueError("Page changed after backup. No update was sent.")
            stage = "submitting page update"
            app.update(delta, page.attrib["lastModifiedTime"])
            stage = "verifying submitted update"
            updated = app.page(page_id, binary=True)
            result_page = page_root(updated, page_id)
            previous = {o.get("objectID") for o in page.findall(Q + "Outline")}
            added = [o for o in result_page.findall(Q + "Outline") if o.get("objectID") not in previous]
            if len(added) != 1 or outline_text(added[0]) != request.body:
                raise RuntimeError("OneNote read-back did not match the submitted text.")
            if request.title is not None:
                if parse_page(updated)["title"] != request.title:
                    raise RuntimeError("OneNote read-back did not match the submitted title.")
            else:
                result_page.remove(added[0])
                if existing_objects(result_page) != existing_objects(page):
                    raise RuntimeError("Existing page objects changed during the update.")
        except Exception as exc:
            detail = f"Failed while {stage}: {exc}"
            if page_id:
                detail += f" Inspect page {page_id}."
            detail += " Check OneNote before any further write."
            try:
                self._finish(preview_id, page_id, None, stage)
            except sqlite3.Error:
                detail += " Could not finalize the local audit."
            raise RuntimeError(detail) from exc
        try:
            self._finish(preview_id, page_id, digest(updated), None)
        except sqlite3.Error as exc:
            raise RuntimeError(f"Page {page_id} updated and verified, but local audit failed.") from exc
        return {**details, "operation": request.operation, "dry_run": False, "page_id": page_id,
                "title": result_page.get("name", ""), "last_modified": result_page.attrib["lastModifiedTime"],
                "backup": str(backup), "operation_id": preview_id, "verified": True}

    def _finish(self, operation_id: str, page_id: str | None, after: str | None, error: str | None):
        with self.store.connect() as db:
            db.execute("UPDATE write_audit SET page_id=?, after_hash=?, result=?, error_message=? "
                       "WHERE operation_id=?", (page_id, after, "failed" if error else "verified",
                                                error, operation_id))
