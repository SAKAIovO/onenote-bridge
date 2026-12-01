import asyncio
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from onenote_bridge import cli, core
from onenote_bridge.server import make_server
from onenote_bridge.storage.audit import local_status
from onenote_bridge.storage.database import Database
from onenote_bridge.storage.permissions import secure_storage


def both_interfaces(bridge, token, monkeypatch, capsys):
    monkeypatch.setattr(core, "default_database", lambda: bridge.store.path)
    monkeypatch.setattr(sys, "argv", ["onenote-bridge", "operation-status", token])
    assert cli.main() == 0
    cli_result = json.loads(capsys.readouterr().out)
    response = asyncio.run(make_server(bridge).call_tool("get_operation_status", {"operation_id": token}))
    assert not response.is_error and json.loads(response.content[0].text) == cli_result
    return cli_result


@pytest.mark.parametrize(("operation", "phase", "case"), [
    ("append", "body_verified", "valid"), ("create", "reconciled", "valid"),
    ("append", "body_verified", "absent"), ("create", "reconciled", "empty"),
    ("append", "reconciled", "not_json"), ("append", "body_verified", "non_object"),
    ("create", "body_verified", "no_verified"), ("append", "reconciled", "false"),
    ("append", "body_verified", "scope"), ("create", "reconciled", "int_as_bool"),
    ("append", "reconciled", "missing_field"), ("create", "body_verified", "page_created"),
    ("create", "reconciled", "op_id"), ("append", "body_verified", "contradiction"),
    ("append", "reconciled", "duplicate"), ("create", "reconciled", "wrong_phase"),
])
def test_persisted_body_evidence(bridge, enabled, app, monkeypatch, capsys, operation, phase, case):
    submit = enabled.append_page if operation == "append" else enabled.create_page
    args = {"body": "synthetic receipt"}
    target = "P" if operation == "append" else "S"
    token = submit(target, **args)["preview_id"]
    opts = {"dry_run": False, "confirm": True, "preview_id": token}
    assert submit(target, **args, **opts)["verified"] is True
    receipt = json.loads(enabled.audit.lookup(token)["receipt"])
    values = {"false": ("verified", False), "scope": ("verification_scope", "title"),
              "int_as_bool": ("verified", 1), "page_created": ("page_created", False),
              "op_id": ("operation_id", "another"), "contradiction": ("content_status", "unknown")}
    if case in values:
        key, value = values[case]
        receipt[key] = value
    if case in ("no_verified", "missing_field"):
        del receipt["verified" if case == "no_verified" else "last_modified"]
    raw = {"absent": None, "empty": "{}", "not_json": "{", "non_object": "[]"}.get(case, json.dumps(receipt))
    if case == "duplicate":
        raw = '{"verified": false,' + raw[1:]
    with enabled.store.connect() as db:
        db.execute("UPDATE write_audit SET phase=?, receipt=? WHERE operation_id=?",
                   ("updating" if case == "wrong_phase" else phase, raw, token))
    before = dict(enabled.audit.lookup(token))
    with monkeypatch.context() as guard:
        guard.setattr(bridge.dispatcher, "call", lambda *_: pytest.fail("status dispatched COM"))
        guard.setattr(enabled.audit, "preview", lambda *_: pytest.fail("status requested a preview"))
        result = both_interfaces(bridge, token, guard, capsys)
    if case == "valid":
        assert result == {"state": "succeeded", "operation_id": token,
                          "receipt": {"verified": True, "verification_scope": "body"}}
    else:
        assert result["state"] == "outcome_unknown" and result["evidence_error"] and "receipt" not in result
        assert submit(target, **args, **opts) == result
    assert dict(enabled.audit.lookup(token)) == before
    assert len(app.updates) == 1 and app.creates == int(operation == "create")


def test_historical_receiptless_success_before_and_after_migration(tmp_path, bridge, monkeypatch, capsys):
    path = tmp_path / "old" / "index.sqlite3"
    secure_storage(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript((Path(__file__).parent / "fixtures/synthetic/v0-audit.sql").read_text())
    expected = {"operation_id": "completed", "state": "succeeded"}
    assert local_status(path, "completed") == expected
    migrated = core.Bridge(Database(path), bridge.dispatcher)
    monkeypatch.setattr(bridge.dispatcher, "call", lambda *_: pytest.fail("historical lookup dispatched COM"))
    assert both_interfaces(migrated, "completed", monkeypatch, capsys) == expected


@pytest.mark.parametrize("raw", [None, "{}", "{", '{"verified":true,"verification_scope":"body"}'])
def test_failed_success_transition_rolls_back_all_fields(enabled, raw):
    token = enabled.append_page("P", "transaction")["preview_id"]
    opts = {"preview_id": token, "confirm": True, "dry_run": False}
    assert enabled.append_page("P", "transaction", **opts)["verified"] is True
    with enabled.store.connect() as db:
        db.execute("UPDATE write_audit SET phase='updating',result='unknown',after_hash=NULL WHERE operation_id=?",
                   (token,))
    before = dict(enabled.audit.lookup(token))
    fields = {"receipt": raw} if raw is not None else {}
    with pytest.raises(ValueError):
        enabled.audit.record(token, result="succeeded", phase="reconciled", after_hash="f" * 64, **fields)
    assert dict(enabled.audit.lookup(token)) == before
