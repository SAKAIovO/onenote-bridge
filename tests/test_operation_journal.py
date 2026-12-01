import asyncio
import json
import sys
from contextlib import closing, contextmanager
from threading import Event, Thread

import pytest

from onenote_bridge import cli
from onenote_bridge.com.dispatcher import Dispatcher
from onenote_bridge.server import make_server
from onenote_bridge.writes import WriteService


def confirm(token):
    return {"dry_run": False, "confirm": True, "preview_id": token}


def test_registration_and_queue_failures(enabled, app, monkeypatch):
    token = enabled.create_page("S", body="one")["preview_id"]
    with enabled.store.connect() as db:
        db.execute("""CREATE TRIGGER stop BEFORE INSERT ON write_audit
                   BEGIN SELECT raise(ABORT,'registration unavailable'); END""")
    with pytest.raises(RuntimeError, match="transaction"):
        enabled.create_page("S", body="one", **confirm(token))
    assert enabled.audit.status(token)["state"] == "not_registered"
    with enabled.store.connect() as db:
        db.execute("DROP TRIGGER stop")
    def queue_failure(*args):
        assert enabled.audit.status(token)["state"] == "pending"
        raise TimeoutError("queue canceled")
    with monkeypatch.context() as patch:
        patch.setattr(enabled.dispatcher, "call", queue_failure)
        with pytest.raises(TimeoutError):
            enabled.create_page("S", body="one", **confirm(token))
    assert enabled.audit.status(token)["state"] == "failed_no_effect"
    with pytest.raises(ValueError, match="failed"):
        enabled.create_page("S", body="one", **confirm(token))
    assert app.creates == len(app.updates) == 0


def test_timeout_before_hierarchy_query_never_submits_again(enabled, app, monkeypatch):
    args = ("S", "manual", "one")
    token = enabled.create_page(*args)["preview_id"]
    def timeout(*args):
        raise TimeoutError("hierarchy timeout")
    with monkeypatch.context() as patch:
        patch.setattr(app, "hierarchy", timeout)
        with pytest.raises(TimeoutError):
            enabled.create_page(*args, **confirm(token))
    assert enabled.audit.status(token)["state"] == "failed_no_effect"
    with pytest.raises(ValueError, match="failed"):
        enabled.create_page(*args, **confirm(token))
    assert app.creates == len(app.updates) == 0


def test_running_timeout_and_payload_conflict(bridge, enabled, app, monkeypatch):
    args = ("P", "once")
    token = enabled.append_page(*args)["preview_id"]
    entered, release = Event(), Event()
    update = app.update
    def slow(*args):
        entered.set()
        assert release.wait(8)
        update(*args)
    monkeypatch.setattr(app, "update", slow)
    with closing(Dispatcher(factory=lambda: app, timeout=0.5)) as dispatcher:
        writer = WriteService(bridge.store, dispatcher)
        errors = []
        def caller():
            try:
                writer.append_page(*args, **confirm(token))
            except TimeoutError as exc:
                errors.append(exc)
        worker = Thread(target=caller)
        worker.start()
        try:
            assert entered.wait(5)
            worker.join(3)
            assert len(errors) == 1
            assert bridge.get_operation_status(token)["state"] == "executing"
            assert enabled.append_page(*args, **confirm(token))["state"] == "executing"
            with pytest.raises(ValueError, match="idempotency conflict"):
                enabled.append_page("P", "other", **confirm(token))
        finally:
            release.set()
        dispatcher.call(lambda a: None, timeout=5)
    assert enabled.audit.status(token)["state"] == "succeeded"
    assert enabled.append_page(*args, **confirm(token))["verified"]
    assert len(app.updates) == 1


def test_committed_response_loss_and_illegal_transition(enabled, app, monkeypatch):
    args = ("S", None, "one")
    token = enabled.create_page(*args)["preview_id"]
    dispatch = enabled.dispatcher.call
    def lose_response(task):
        assert dispatch(task)["verified"]
        raise TimeoutError("response lost")
    with monkeypatch.context() as patch:
        patch.setattr(enabled.dispatcher, "call", lose_response)
        with pytest.raises(TimeoutError):
            enabled.create_page(*args, **confirm(token))
    assert enabled.audit.status(token)["state"] == "succeeded"
    with pytest.raises(ValueError, match="verified body"):
        enabled.audit.record(token, result="succeeded")
    with pytest.raises(ValueError, match="Illegal"):
        enabled.audit.record(token, phase="creating")
    with pytest.raises(ValueError, match="Illegal"):
        enabled.audit.record(token, result="unknown")
    with pytest.raises(ValueError, match="no longer pending"):
        enabled.audit.start(token)
    assert enabled.create_page(*args, **confirm(token))["page_created"]
    assert app.creates == len(app.updates) == 1


def test_failed_final_commit_and_restart(enabled, app, monkeypatch):
    args = ("P", "once")
    token = enabled.append_page(*args)["preview_id"]
    connect = enabled.store.connect
    @contextmanager
    def fail_commit():
        with connect() as db:
            yield db
            row = db.execute("SELECT result FROM write_audit WHERE operation_id=?", (token,)).fetchone()
            if db.in_transaction and row and row[0] == "succeeded":
                raise RuntimeError("injected final commit failure")
    with monkeypatch.context() as patch:
        patch.setattr(enabled.store, "connect", fail_commit)
        with pytest.raises(RuntimeError, match="unknown"):
            enabled.append_page(*args, **confirm(token))
    restarted = WriteService(enabled.store, enabled.dispatcher)
    assert restarted.audit.status(token)["state"] == "outcome_unknown"
    assert len(app.updates) == 1
    assert restarted.append_page(*args, **confirm(token))["verified"]
    assert len(app.updates) == 1


def test_status_interfaces_do_not_start_com_or_create_storage(bridge, monkeypatch, tmp_path, capsys):
    def forbidden(*args):
        raise AssertionError("status invoked dispatcher")
    monkeypatch.setattr(bridge.dispatcher, "call", forbidden)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["onenote-bridge", "operation-status", "absent"])
    assert cli.main() == 0 and not (tmp_path / "OneNoteBridge").exists()
    status = json.loads(capsys.readouterr().out)
    reply = asyncio.run(make_server(bridge).call_tool("get_operation_status", {"operation_id": "absent"}))
    assert json.loads(reply.content[0].text) == status == {"operation_id": "absent", "state": "not_registered"}


def test_unallocated_unknown_replay_rechecks_original_notebook(enabled, app, monkeypatch):
    get_tree = app.hierarchy
    token = enabled.create_page("S", body="once")["preview_id"]
    def lost(_):
        raise TimeoutError("lost allocation reply")
    monkeypatch.setattr(app, "create", lost)
    with pytest.raises(RuntimeError, match="unknown"):
        enabled.create_page("S", body="once", **confirm(token))
    before = dict(enabled.audit.lookup(token))
    assert before["page_id"] is None and before["notebook_id"] == "B"
    monkeypatch.setattr(app, "hierarchy", lambda: get_tree().replace('ID="B"', 'ID="other"'))
    with pytest.raises(PermissionError, match="moved"):
        enabled.create_page("S", body="once", **confirm(token))
    assert dict(enabled.audit.lookup(token)) == before and not app.updates
