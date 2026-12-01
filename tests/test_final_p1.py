"""Cold protocol sessions and historical journal evidence, using only synthetic data."""
import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from functools import partial
from pathlib import Path

import pytest
from conftest import FakeOneNote
from mcp import Client, StdioServerParameters
from test_third_p1_receipts import both_interfaces

import onenote_bridge
from onenote_bridge import cli, core
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.com.mutex import named_mutex
from onenote_bridge.storage.audit import WriteAudit
from onenote_bridge.storage.database import Database, default_database
from onenote_bridge.storage.permissions import secure_storage
from onenote_bridge.writes import Change


def synthetic_stdio():
    # Instrument only the OneNote boundary. Dispatch, CLI serve, MCP, and SQLite are real.
    class ObservedOneNote(FakeOneNote):
        def create(self, section_id):
            with Path(os.environ["CALL_LOG"]).open("a") as log:
                print("CreateNewPage", file=log)
            return super().create(section_id)

        def update(self, *args, **kwargs):
            with Path(os.environ["CALL_LOG"]).open("a") as log:
                print("UpdatePageContent", file=log)
            return super().update(*args, **kwargs)

    core.Dispatcher = partial(Dispatcher, factory=ObservedOneNote)
    return cli.main()


def protocol_env(tmp_path):
    return {"LOCALAPPDATA": str(tmp_path), "CALL_LOG": str(tmp_path / "calls"),
            "ONENOTE_WRITE_ENABLED": "0", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(Path(onenote_bridge.__file__).resolve().parents[1])}


def cli_status(token, env):
    run = subprocess.run([sys.executable, "-B", "-m", "onenote_bridge", "operation-status", token],
                         capture_output=True, env={**os.environ, **env}, check=True, timeout=30)
    return json.loads(run.stdout)


async def query(client, token):
    reply = await client.call_tool("get_operation_status", {"operation_id": token})
    assert not reply.is_error
    return json.loads(reply.content[0].text)


@pytest.mark.parametrize("mode", ["no_database", "checkpointed", "active_wal"])
def test_cold_stdio_status(tmp_path, monkeypatch, mode, record_property):
    env = protocol_env(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", env["LOCALAPPDATA"])
    token = "a" * 32
    path = default_database()

    def persisted():
        if not path.parent.exists():
            return None
        # Never open a writer as the observer. Hash the checkpointed family as well.
        active = mode == "active_wal"
        uri = path.as_uri() + ("?mode=ro" if active else "?mode=ro&immutable=1")
        files = {p.name: (p.stat().st_size if active else hashlib.sha256(p.read_bytes()).hexdigest())
                 for p in path.parent.iterdir() if p.is_file()}
        with closing(sqlite3.connect(uri, uri=True)) as reader:
            row = reader.execute("SELECT * FROM write_audit WHERE operation_id=?", (token,)).fetchone()
            return files, row

    async def sessions(expected, initial):
        params = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        for _ in range(2):
            async with Client(params) as client:  # __aenter__ completes the initialize handshake.
                assert persisted() == initial
                for _ in range(2):
                    assert await query(client, token) == expected
                    assert persisted() == initial
            assert persisted() == initial

    connection = None
    try:
        if mode == "no_database":
            expected = {"operation_id": token, "state": "not_registered"}
        else:
            audit = WriteAudit(Database(path))
            if mode == "active_wal":
                connection = sqlite3.connect(path)
                connection.execute("BEGIN")
                connection.execute("SELECT * FROM write_audit").fetchall()  # Pin pre-reservation snapshot.
            with named_mutex(audit.owner_lock("submit_fixture"), 0):
                audit.preview(token, "fingerprint", "revision", "B", "S")
                audit.reserve(token, Change("append", "P", "body"), "fingerprint", "submit_fixture", None)
            assert audit.lookup(token)["result"] == "pending"
            expected = {"operation_id": token, "state": "outcome_unknown", "evidence_error": "submitter_unavailable"}
        initial = persisted()
        assert cli_status(token, env) == expected
        assert persisted() == initial
        asyncio.run(sessions(expected, initial))
        assert cli_status(token, env) == expected
        assert persisted() == initial
        assert not Path(env["CALL_LOG"]).exists()
        record_property("cold_status", json.dumps({"mode": mode, "sessions": 2, "queries_per_session": 2,
                        "status": expected, "native_create": 0, "native_update": 0, "unchanged_at_all_checkpoints": True}))
    finally:
        if connection is not None:
            connection.close()


@pytest.mark.parametrize("missing_owner", [False, True])
def test_write_service_recovery_preserves_orphan(enabled, app, missing_owner):
    pending = enabled.append_page("P", "synthetic")["preview_id"]
    with enabled.store.connect() as db:
        fingerprint = db.execute("SELECT request_hash FROM write_previews WHERE preview_id=?", (pending,)).fetchone()[0]
    enabled.audit.reserve(pending, Change("append", "P", "synthetic"), fingerprint, "departed", None)
    with enabled.store.connect() as db:
        if missing_owner:
            db.execute("UPDATE write_audit SET submit_owner=NULL WHERE operation_id=?", (pending,))
        db.execute("INSERT INTO write_audit(operation_id,result,phase) VALUES('interrupted','started','updating')")
    before = dict(enabled.audit.lookup(pending))
    enabled.audit.recover()
    assert enabled.audit.lookup("interrupted")["result"] == "unknown"
    result = enabled.append_page("P", "synthetic", preview_id=pending, dry_run=False, confirm=True)
    assert result == {"operation_id": pending, "state": "outcome_unknown", "evidence_error": "submitter_unavailable"}
    assert dict(enabled.audit.lookup(pending)) == before and app.creates == len(app.updates) == 0


@pytest.mark.parametrize(("case", "reason"), [
    ("old_create", None), ("old_append", None), ("modern", None),
    ("error", "contradictory_success_state"), ("missing", "missing_receipt"),
    ("broken", "invalid_receipt_json"), ("duplicate", "invalid_receipt_json"),
    ("incomplete", "invalid_receipt_backup"), ("wrong_page", "invalid_receipt_page_id"),
    ("wrong_id", "invalid_receipt_operation_id"), ("wrong_type", "invalid_receipt_verified"),
    ("wrong_state", "contradictory_success_state"), ("failed_state", "contradictory_success_state"),
    ("modern_verified", "invalid_legacy_provenance"), ("false_origin", "invalid_legacy_provenance"),
    ("modern_fields", "unexpected_receipt_fields"), ("digest", "invalid_after_hash"),
])
def test_success_history_interfaces(bridge, enabled, app, monkeypatch, capsys, case, reason):
    create = case == "old_create"
    submit, target = (enabled.create_page, "S") if create else (enabled.append_page, "P")
    token = submit(target, body="fixture")["preview_id"]
    opts = {"body": "fixture", "dry_run": False, "confirm": True, "preview_id": token}
    submit(target, **opts)
    actual = json.loads(enabled.audit.lookup(token)["receipt"])
    keys = ["operation", "operation_id", "page_id", "backup", "last_modified", "dry_run", "verified"]
    if create:
        keys.append("title_update_atomic")
    receipt = {k: actual[k] for k in keys}
    if case == "incomplete":
        del receipt["backup"]
    elif case == "modern_fields":
        receipt = actual
    elif case == "wrong_page":
        receipt["page_id"] = "OTHER"
    elif case == "wrong_id":
        receipt["operation_id"] = "different"
    elif case == "wrong_type":
        receipt["verified"] = 1
    raw = {"missing": None, "broken": "{", "duplicate": '{"verified":false,' + json.dumps(receipt)[1:]}.get(
        case, json.dumps(receipt))
    with enabled.store.connect() as db:
        if case == "modern_verified":
            db.execute("UPDATE write_audit SET phase='verified' WHERE operation_id=?", (token,))
        elif case != "modern":
            db.execute("""UPDATE write_audit SET phase='verified',result=?,receipt=?,error_message=?,
                submit_owner=NULL,intent_hash=NULL,revision=NULL,legacy_phase=?,legacy_result='succeeded',
                review_id=operation_id WHERE operation_id=?""",
                ({"wrong_state": "bogus", "failed_state": "failed"}.get(case, "succeeded"), raw,
                 "unresolved" if case == "error" else None, None if case == "false_origin" else "verified", token))
            if case == "digest":
                db.execute("UPDATE write_audit SET after_hash='bad' WHERE operation_id=?", (token,))
    before = dict(enabled.audit.lookup(token))
    result = both_interfaces(bridge, token, monkeypatch, capsys)
    expected = {"operation_id": token, "state": "succeeded"}
    if reason:
        expected.update(state="outcome_unknown", evidence_error=reason)
        assert submit(target, **opts) == expected
    elif case == "modern":
        expected["receipt"] = {"verified": True, "verification_scope": "body"}
    assert result == expected and dict(enabled.audit.lookup(token)) == before
    assert app.creates == int(create) and len(app.updates) == 1


def test_v0_success_requires_original_evidence(tmp_path, bridge, monkeypatch, capsys):
    path = tmp_path / "v0" / "index.sqlite3"
    secure_storage(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript((Path(__file__).parent / "fixtures/synthetic/v0-audit.sql").read_text())
        for token, before, after, error in [
                ("old-create", None, "f" * 64, None), ("missing-hash", None, None, None),
                ("conflict", None, "f" * 64, "could not verify")]:
            db.execute("INSERT INTO write_audit VALUES(?,'create','P','old',?,?,'verified',?)",
                       (token, before, after, error))
        db.execute("INSERT INTO write_audit VALUES('wrong-result','create','P','old',NULL,?,'succeeded',NULL)",
                   ("f" * 64,))
        db.commit()
    cases = [("old-create", None), ("missing-hash", "invalid_after_hash"), ("conflict", "contradictory_success_state"),
             ("wrong-result", "contradictory_success_state")]
    monkeypatch.setattr(core, "default_database", lambda: path)
    original = {token: core.Bridge.local_operation_status(token) for token, _ in cases}
    migrated = core.Bridge(Database(path), bridge.dispatcher)
    for token, reason in cases:
        result = both_interfaces(migrated, token, monkeypatch, capsys)
        assert result == original[token]
        assert result["state"] == ("outcome_unknown" if reason else "succeeded")
        assert result.get("evidence_error") == reason


@pytest.mark.parametrize("phase", ["verified", "reconciled"])
def test_v1_verified_before_and_after_real_migration(tmp_path, monkeypatch, phase):
    env = protocol_env(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", env["LOCALAPPDATA"])
    path = default_database()
    secure_storage(path)
    token = "a1" * 16
    receipt = {"operation": "append", "operation_id": token, "page_id": "P", "backup": "synthetic.xml",
               "last_modified": "2026-01-01T00:00:00Z", "dry_run": False, "verified": True}
    with closing(sqlite3.connect(path)) as db:
        db.executescript((Path(__file__).parent / "fixtures/synthetic/v0-audit.sql").read_text())
        for field in ("request_hash", "body_hash", "section_id", "requested_title", "prior_ids", "phase",
                      "backup", "receipt", "candidate_ids"):
            db.execute(f"ALTER TABLE write_audit ADD COLUMN {field} TEXT")
        db.execute("PRAGMA user_version=1")
        db.execute("""INSERT INTO write_audit(operation_id,operation_type,page_id,timestamp,before_hash,after_hash,
            result,request_hash,body_hash,section_id,phase,backup,receipt) VALUES(?,'append','P','old',?,?,
            'succeeded',?,?,'S',?,'synthetic.xml',?)""", (token, *["a"*64]*4, phase, json.dumps(receipt)))
        db.commit()

    async def check():
        params = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        expected = {"operation_id": token, "state": "succeeded"}
        assert cli_status(token, env) == expected
        async with Client(params) as client:
            assert await query(client, token) == expected

    asyncio.run(check())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
    Database(path)
    asyncio.run(check())
    assert not Path(env["CALL_LOG"]).exists()


if __name__ == "__main__":
    sys.exit(synthetic_stdio())
