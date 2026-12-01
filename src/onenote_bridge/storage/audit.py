"""Durable write evidence and single-use previews. Each method owns one transaction."""
import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

import pywintypes

from ..com.mutex import named_mutex, owner_present
from .database import storage_mutexes
from .permissions import DataPermissions, check_location, open_object
from .snapshots import SnapshotRejected, admitted_backup, discard_backup, snapshot_bytes
from .sync import digest, now

RESOLUTIONS = ("confirmed_success", "confirmed_not_executed", "abandoned", "other_verified")
BODY_PHASES = {"body_verified", "reconciled"}


def receipt_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_receipt_field")
    return obj


def check_legacy_origin(row):
    if any(row.get(k) is not None for k in ("submit_owner", "intent_hash", "revision")):
        raise ValueError("invalid_legacy_provenance")
    if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("operation_id", "page_id", "timestamp")):
        raise ValueError("invalid_legacy_identity")
    if "review_id" in row:
        # Schema v2 migration captures the original result and phase before any conversion.
        results = ("verified", "succeeded") if row["phase"] is None else ("succeeded",)
        if (row["review_id"] != row["operation_id"] or row["legacy_phase"] != row["phase"]
                or row["legacy_result"] not in results):
            raise ValueError("invalid_legacy_provenance")


def success_receipt(row):
    """Validate the evidence actually persisted by the corresponding journal writer."""
    phase = row.get("phase")
    if phase == "invalid_v0_success":
        raise ValueError("contradictory_success_state")
    v0 = phase is None
    legacy = phase == "verified"
    if phase not in BODY_PHASES and not (v0 or legacy):
        raise ValueError("unexpected_success_phase")
    # Only the original eight-column journal wrote result='verified'.
    expected_result = "verified" if "phase" not in row else "succeeded"
    if row["result"] != expected_result or row.get("error_message") is not None:
        raise ValueError("contradictory_success_state")
    if row["operation_type"] not in ("append", "create"):
        raise ValueError("invalid_operation_type")
    if v0:
        check_legacy_origin(row)
    hash_fields = ["before_hash", "after_hash"]
    if v0 and row["operation_type"] == "create":
        if row.get("before_hash") is not None:
            raise ValueError("invalid_before_hash")
        hash_fields.remove("before_hash")
    for key in hash_fields:
        if not isinstance(row.get(key), str) or not re.fullmatch("[0-9a-f]{64}", row[key]):
            raise ValueError("invalid_" + key)
    if v0:
        # v0 stored the verified result and page digest(s), with no receipt column.
        if any(row.get(k) is not None for k in ("request_hash", "body_hash", "section_id", "requested_title",
                                                 "prior_ids", "backup", "receipt", "candidate_ids", "notebook_id")):
            raise ValueError("invalid_v0_evidence")
        return None
    raw = row.get("receipt")
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("missing_receipt")
    try:
        receipt = json.loads(raw, object_pairs_hook=receipt_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid_receipt_json") from None
    if type(receipt) is not dict:
        raise ValueError("invalid_receipt_object")

    # The pre-title-fallback writer also used 'reconciled' after a lost reply.
    if (phase == "reconciled" and row.get("notebook_id") is None
            and "verification_scope" not in receipt):
        legacy = True
    if legacy:
        check_legacy_origin(row)
        if not isinstance(row.get("section_id"), str) or not row["section_id"].strip():
            raise ValueError("invalid_legacy_section")
        for key in ("request_hash", "body_hash"):
            if not isinstance(row.get(key), str) or not re.fullmatch("[0-9a-f]{64}", row[key]):
                raise ValueError("invalid_" + key)

    expected = {"operation": row.get("operation_type"), "operation_id": row.get("operation_id"),
                "page_id": row.get("page_id"), "backup": row.get("backup"), "dry_run": False,
                "verified": True}
    if not legacy:
        expected.update(verification_scope="body", content_status="written", concurrency_guarantee="none",
                        title_action="skipped", title_applied=False)
    if row["operation_type"] == "create":
        expected["title_update_atomic"] = False
        if not legacy:
            expected.update(status="partial_success", page_created=True, title_status="manual_required")
    for key, value in expected.items():
        if (value is None or (isinstance(value, str) and not value)
                or type(receipt.get(key)) is not type(value) or receipt[key] != value):
            raise ValueError("invalid_receipt_" + key)
    allowed = set(expected) | {"last_modified"}
    if not legacy and row["operation_type"] == "create":
        if not isinstance(receipt.get("action_required"), str) or not receipt["action_required"].strip():
            raise ValueError("invalid_receipt_action_required")
        allowed.add("action_required")
    if receipt.keys() - allowed:
        raise ValueError("unexpected_receipt_fields")
    try:
        if datetime.fromisoformat(receipt.get("last_modified", "")).tzinfo is None:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("invalid_receipt_last_modified") from None
    return None if legacy else receipt


def success_status(row):
    try:
        receipt = success_receipt(dict(row))
    except ValueError as exc:
        return {"state": "outcome_unknown", "evidence_error": str(exc)}
    result = {"state": "succeeded"}
    if receipt:
        result["receipt"] = {k: receipt[k] for k in ("verified", "verification_scope")}
    return result


def claims_success(row):
    return (row["result"] in ("succeeded", "verified") or
            dict(row).get("phase") in (*BODY_PHASES, "verified") and row["result"] != "manually_resolved")


def intent_hash(fingerprint, notebook_id, section_id, revision):
    return digest(json.dumps([fingerprint, notebook_id, section_id, revision]))


def review_state(row):
    if row["result"] == "manually_resolved":
        return "manually_resolved"
    if row["result"] in ("succeeded", "failed"):
        return row["result"]
    if row["review_id"] and (not row["section_id"] or not row["request_hash"]
                            or row["phase"] == "legacy_manual_review"
                            or row["result"] not in ("started", "unknown")):
        return "legacy_unresolved"
    return row["result"]


def public_state(row):
    if claims_success(row):
        return success_status(row)["state"]
    state = review_state(row)
    if state == "failed" and row["operation_type"] == "create" and row["page_id"]:
        return "partial_success"
    return {"started": "executing", "failed": "failed_no_effect", "unknown": "outcome_unknown"}.get(state, state)


def journal_state(row, mutex):
    state = public_state(row)
    if state == "executing" and not owner_present(mutex + "_" + row["operation_id"]):
        return "outcome_unknown"
    if state == "pending" and not any(
        owner_present(mutex + "_" + owner) for owner in (row["submit_owner"], row["operation_id"])
        if isinstance(owner, str) and owner
    ):
        return "outcome_unknown"
    return state


def _read_status_row(path, token):
    with ExitStack() as stack:
        uri = path.as_uri() + "?mode=ro"
        wal = Path(str(path) + "-wal")
        if not wal.exists():
            # SQLite normally creates WAL/SHM even for mode=ro on a checkpointed DB.
            # Only bypass WAL when the main file is pinned against writers and
            # replacement, and there is no journal awaiting recovery.
            try:
                stack.enter_context(open_object(path, False, read=True))
            except pywintypes.error as exc:
                if exc.winerror != 32:  # A concurrent writer needs normal SQLite locking.
                    raise
            else:
                if not wal.exists() and not Path(str(path) + "-journal").exists():
                    uri += "&immutable=1"
        db = stack.enter_context(closing(sqlite3.connect(uri, uri=True)))
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1, 2):
            raise ValueError("Unsupported Bridge schema version.")
        return db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone()


def local_status(path, token):
    # The standalone status command must also work before any local database exists.
    check_location(path.parent)
    if not path.parent.exists():
        return {"operation_id": token, "state": "not_registered"}
    permissions = DataPermissions()
    permissions.check(path.parent, True, root=True)
    if not path.exists():
        return {"operation_id": token, "state": "not_registered"}
    permissions.check(path)
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            permissions.check(Path(str(path) + suffix))
        except pywintypes.error as exc:
            if exc.winerror != 2:
                raise
    row = _read_status_row(path, token)
    if row is None:
        return {"operation_id": token, "state": "not_registered"}
    if claims_success(row):
        return {"operation_id": token, **success_status(row)}
    if "submit_owner" not in dict(row):
        return {"operation_id": token, "state": "legacy_unresolved"}

    mutex = storage_mutexes(path)[1]
    state = journal_state(row, mutex)
    if state == "outcome_unknown" and row["result"] in ("pending", "started"):
        # The writer commits before releasing its mutex. End the old read snapshot
        # and observe that commit before reporting an orphaned operation.
        row = _read_status_row(path, token)
        if row is None:
            return {"operation_id": token, "state": "not_registered"}
        if claims_success(row):
            return {"operation_id": token, **success_status(row)}
        state = journal_state(row, mutex)
        if state == "outcome_unknown" and row["result"] == "pending":
            return {"operation_id": token, "state": state, "evidence_error": "submitter_unavailable"}
    return {"operation_id": token, "state": state}


class WriteAudit:
    def __init__(self, store):
        self.store = store

    def owner_lock(self, owner):
        return self.store.write_mutex + "_" + owner

    def state(self, row):
        return journal_state(row, self.store.write_mutex)

    def status(self, token):
        return local_status(self.store.path, token)

    def recover(self):
        # Only a worker holding write_mutex may enter the external-effect boundary.
        try:
            with named_mutex(self.store.write_mutex, 0), self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""UPDATE write_audit SET result='unknown' WHERE result='started'""")
        except TimeoutError:
            pass  # A live writer owns the boundary. Its journal is authoritative.

    def record(self, token, *, retained_backup=None, **fields):
        # Each phase is visible to an independent connection before the next COM call.
        with ExitStack() as handles, self.store.connect() as db:
            if "result" in fields and fields["result"] not in {"succeeded", "unknown", "failed"}:
                raise ValueError("Illegal operation journal transition.")
            previous = ("started", "unknown") if "result" in fields else ("started", "started")
            phase = fields.get("phase")
            predecessor = {"reserved": "preflight", "creating": "reserved", "allocated": "creating",
                           "updating": "prepared", "body_verified": "updating", "reconciled": "updating"}
            if phase is not None and phase not in predecessor:
                raise ValueError("Illegal operation journal phase.")
            if (fields.get("result") == "succeeded") != (phase in BODY_PHASES):
                raise ValueError("A successful transition requires a verified body.")
            if retained_backup is not None:
                if fields.get("result") != "unknown":
                    raise ValueError("Only an uncertain operation may retain a recovery snapshot.")
                row = self.lookup(token)
                if (row is None or row["phase"] != "updating" or row["result"] not in ("started", "unknown")
                        or row["backup"] != str(retained_backup)):
                    raise ValueError("Illegal snapshot retention boundary.")
                try:
                    handles.enter_context(admitted_backup(self, row, retained_backup))
                except SnapshotRejected as exc:
                    reason = "snapshot rejected: " + str(exc)
                    try:
                        discard_backup(retained_backup, token, self, reason)
                    except RuntimeError as cleanup_error:
                        reason += "; " + str(cleanup_error)
                    fields["error_message"] = reason
                    retained_backup = None
            assignments = ", ".join(f"{key}=?" for key in fields)
            changed = db.execute(f"UPDATE write_audit SET {assignments} WHERE operation_id=? "
                                 "AND result IN (?,?) AND (? IS NULL OR phase=?)",
                                 (*fields.values(), token, *previous, phase, predecessor.get(phase)))
            if changed.rowcount != 1:
                raise ValueError("Illegal operation journal transition.")
            if phase in BODY_PHASES:
                if not fields.get("receipt"):
                    raise ValueError("missing_receipt")
                row = db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone()
                success_receipt(dict(row))  # Failure rolls back the entire phase transition.
            if retained_backup is not None:
                db.execute("""INSERT INTO backup_events(operation_id,timestamp,event,path)
                              SELECT ?,?,'retained',? WHERE coalesce(
                              (SELECT event FROM backup_events WHERE operation_id=? ORDER BY event_id DESC LIMIT 1),
                              '') != 'retained'""", (token, now(), str(retained_backup), token))

    def lookup(self, token):
        with self.store.connect() as db:
            return db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone()

    def unresolved(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT * FROM write_audit WHERE
                coalesce(result,'') NOT IN ('failed','manually_resolved') OR phase IN ('body_verified','reconciled','verified')
                ORDER BY timestamp, operation_id""")
            return [{"record_id": r["review_id"] or r["operation_id"], "operation_type": r["operation_type"],
                     "notebook_id": r["notebook_id"], "section_id": r["section_id"],
                     "page_id": r["page_id"], "state": state} for r in rows
                    if (state := self.state(r)) not in ("succeeded", "manually_resolved")]

    @staticmethod
    def _review_row(db, record_id):
        row = db.execute("SELECT * FROM write_audit WHERE coalesce(review_id,operation_id)=?",
                         (record_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown operation record ID.")
        return row

    def show(self, record_id):
        with self.store.connect() as db:
            db.execute("BEGIN")
            row = self._review_row(db, record_id)
            resolution = db.execute("SELECT * FROM operation_resolutions WHERE record_id=?",
                                    (record_id,)).fetchone()
            # Maintenance can inspect original metadata without retrieving cached note titles.
            evidence = {k: v for k, v in dict(row).items() if k not in ("requested_title", "receipt")}
            events = db.execute("""SELECT timestamp,event,path FROM backup_events
                                   WHERE operation_id=? ORDER BY event_id""", (row["operation_id"],))
            return {"record": evidence, "state": self.state(row), "backup_events": [dict(e) for e in events],
                    "resolution": dict(resolution) if resolution else None}

    def resolve(self, record_id, outcome, reason, *, confirm=False):
        if confirm is not True or not reason.strip() or outcome not in RESOLUTIONS:
            raise ValueError("Confirmation, a verified outcome and a reason are required.")
        with named_mutex(self.store.write_mutex, 0), self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._review_row(db, record_id)
            before = self.state(row)
            if before == "pending":
                raise ValueError("Operation is still pending in a live submitter.")
            if before in ("succeeded", "failed_no_effect", "partial_success", "manually_resolved"):
                raise ValueError("Operation is already closed.")
            db.execute("INSERT INTO operation_resolutions VALUES(?,?,?,?,?,?,?)",
                       (record_id, now(), DataPermissions().user, reason.strip(), outcome,
                        before, "manually_resolved"))
            db.execute("""UPDATE write_audit SET result='manually_resolved'
                          WHERE coalesce(review_id,operation_id)=?""", (record_id,))
        return self.show(record_id)

    def preview(self, token, fingerprint, revision, notebook_id, section_id):
        with self.store.connect() as db:
            db.execute("DELETE FROM write_previews WHERE expires_at <= unixepoch()")
            db.execute("""INSERT INTO write_previews(preview_id,request_hash,revision,expires_at,
                notebook_id,section_id,intent_hash) VALUES(?,?,?,unixepoch()+900,?,?,?)""",
                       (token, fingerprint, revision, notebook_id, section_id,
                        intent_hash(fingerprint, notebook_id, section_id, revision)))

    def reserve(self, token, request, fingerprint, owner, title_policy):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone()
            if row:
                if row["request_hash"] != fingerprint:
                    raise ValueError("Preview idempotency conflict: different or unverifiable request.")
                return row
            preview = db.execute("""SELECT * FROM write_previews WHERE preview_id=? AND request_hash=?
                                  AND expires_at > unixepoch()""", (token, fingerprint)).fetchone()
            if not preview or not preview["intent_hash"]:
                raise ValueError("Preview expired, changed or missing scope. Preview again.")
            page_id = request.target if request.operation == "append" else None
            matching = db.execute("""SELECT * FROM write_audit
                WHERE operation_type=? AND ((operation_type='append' AND page_id=?) OR
                (operation_type='create' AND section_id=? AND (notebook_id IS NULL OR notebook_id=?))) AND
                (coalesce(result,'') NOT IN ('failed','manually_resolved') OR phase IN ('body_verified','reconciled','verified'))""",
                                  (request.operation, page_id, preview["section_id"], preview["notebook_id"]))
            for row in matching:
                state = public_state(row)
                if state == "manually_resolved":
                    continue
                if state != "succeeded" or (row["phase"] == "reconciled" and row["request_hash"] == fingerprint):
                    blocked = row["review_id"] or row["operation_id"]
                    raise ValueError(f"Inspect operation {blocked} before another write. Manual review required.")
            db.execute("DELETE FROM write_previews WHERE preview_id=?", (token,))
            db.execute("""INSERT INTO write_audit(operation_id,operation_type,page_id,timestamp,
                result,request_hash,body_hash,notebook_id,section_id,requested_title,phase,receipt,
                submit_owner,intent_hash,revision) VALUES(?,?,?,?,'pending',?,?,?,?,?,'queued',?,?,?,?)""",
                       (token, request.operation, page_id, now(), fingerprint, digest(request.body),
                        preview["notebook_id"], preview["section_id"], request.title,
                        json.dumps(title_policy) if title_policy else None, owner,
                        preview["intent_hash"], preview["revision"]))
        return None

    def start(self, token):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT submit_owner FROM write_audit WHERE operation_id=? AND result='pending'",
                                 (token,)).fetchone()
            if not pending or not owner_present(self.owner_lock(pending[0])):
                raise ValueError("Operation no longer pending with a live submitter.")
            changed = db.execute("""UPDATE write_audit SET result='started',phase='preflight'
                                 WHERE operation_id=? AND result='pending'""", (token,))
            if changed.rowcount != 1:
                raise ValueError("Operation no longer pending. Query operation status.")

    def fail_pending(self, token):
        with self.store.connect() as db:
            db.execute("""UPDATE write_audit SET result='failed',error_message='stopped before execution'
                          WHERE operation_id=? AND result='pending'""", (token,))

    def backup_event(self, token, event, path, *, reason=None):
        with self.store.connect() as db:
            db.execute("""INSERT INTO backup_events(operation_id,timestamp,event,path) VALUES(?,?,?,?)""",
                       (token, now(), event, str(path)))
            if reason is not None:
                db.execute("UPDATE write_audit SET error_message=? WHERE operation_id=?", (reason, token))

    def snapshot_path(self, token, event):
        with self.store.connect() as db:
            row = db.execute("""SELECT path FROM backup_events WHERE operation_id=? AND event=?
                                ORDER BY event_id DESC LIMIT 1""", (token, event)).fetchone()
            return Path(row[0]) if row else None

    def last_backup_event(self, token, path=None):
        with self.store.connect() as db:
            row = db.execute("""SELECT event FROM backup_events WHERE operation_id=?
                                AND (? IS NULL OR path=?) ORDER BY event_id DESC LIMIT 1""",
                             (token, str(path) if path else None, str(path))).fetchone()
            return row[0] if row else None

    def cleanup_pending(self, token, reason):
        with self.store.connect() as db:
            db.execute("""UPDATE write_audit SET error_message=? WHERE operation_id=?
                          AND result IN ('started','unknown','failed')""",
                       ("snapshot cleanup pending: " + reason, token))

    def prepared(self, page_id, token, original, backup):
        with self.store.connect() as db:
            db.execute("""INSERT INTO backup_events(operation_id,timestamp,event,path)
                          VALUES(?,?,'published',?)""", (token, now(), str(backup)))
            db.execute("INSERT OR REPLACE INTO dirty_pages VALUES(?,?)", (page_id, token))
            changed = db.execute("""UPDATE write_audit SET before_hash=?,backup=?,phase='prepared'
                          WHERE operation_id=? AND result='started' AND
                          ((operation_type='create' AND phase='allocated') OR
                           (operation_type='append' AND phase='reserved'))""",
                                 (hashlib.sha256(snapshot_bytes(original)).hexdigest(), str(backup), token))
            if changed.rowcount != 1:
                raise ValueError("Illegal backup preparation boundary.")
