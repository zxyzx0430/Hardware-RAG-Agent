"""Serialize write admission across private graph IDs and reclaim only terminal graphs."""
from datetime import datetime, timezone

import pytest

from app.api import crud
from app.api.session_owner import bind_new_session_owner
from app.db.models import Session
from app.db.run_store import OwnedRunConflict, RunStore
from src.agent import agent_factory
from tests.conftest import context_archive_scope


def _thread(index):
    return f"hwrag-request:{index:032x}"


def test_private_run_conflicts_are_business_session_scoped(context_archive_scope):
    store = RunStore(context_archive_scope.factory)
    original = store.create_run("owner-session", thread_id=_thread(1))
    with pytest.raises(OwnedRunConflict):
        store.create_run("owner-session", thread_id=_thread(2))
    with pytest.raises(OwnedRunConflict):
        store.create_run("owner-session", thread_id="owner-session")
    other = store.create_run("other-session", thread_id=_thread(3))
    assert other.session_id == "other-session"

    store.update_run_status(original.id, "interrupted")
    replacement = store.create_run("owner-session", thread_id=_thread(4))
    assert store.claim_run_status(original.id, expected_status="interrupted", status="running") is None
    store.update_run_status(replacement.id, "completed")
    assert store.claim_run_status(original.id, expected_status="interrupted", status="running") is not None


def test_graph_inventory_and_reaper_preserve_live_and_unrelated(context_archive_scope, monkeypatch):
    owner = {"anonymous": False, "provider": "fixture", "api_key": "one-owner"}
    factory = context_archive_scope.factory
    with factory.begin() as db:
        session = Session(id="owned-prune")
        db.add(session)
        bind_new_session_owner(db, session, owner, datetime.now(timezone.utc))
    store = RunStore(factory)
    old = store.create_run("owned-prune", thread_id=_thread(1), status="completed")
    latest = store.create_run("owned-prune", thread_id=_thread(2), status="completed")
    paused = store.create_run("owned-prune", thread_id=_thread(3), status="awaiting_confirmation")
    unrelated = store.create_run("other-session", thread_id=_thread(4), status="completed")
    removed = []
    monkeypatch.setattr(agent_factory, "delete_thread_checkpoint_direct",
                        lambda thread_id: removed.append(thread_id) is None)
    with pytest.raises(PermissionError):
        crud.prune_completed_request_graphs("owned-prune", owner | {"api_key": "not-owner"}, retain=1)
    crud.prune_completed_request_graphs("owned-prune", owner, retain=1)
    assert removed == [old.thread_id]
    assert store.get_run(old.id).thread_id is None
    assert store.get_run(latest.id).thread_id == latest.thread_id
    assert store.get_run(paused.id).thread_id == paused.thread_id
    assert store.get_run(unrelated.id).thread_id == unrelated.thread_id
    with factory() as db:
        assert set(crud._owned_request_graph_threads(db, "owned-prune")) == {
            latest.thread_id, paused.thread_id,
        }
