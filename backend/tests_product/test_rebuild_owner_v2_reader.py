"""Use real SQLite, source writes, authenticated owner scopes and tool reads."""

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api import common, crud, rolling_history_owner_scope
from app.api.compaction_archive import bind_compaction_archive, make_compaction_scope
from app.api.dependencies import current_user_optional
from app.api.rolling_history_owner_tool_scope import rolling_history_owner_tool_scope
from app.api.rolling_revision_store import rolling_history_v2_owner_scope
from app.api.session_epoch import read_session_delete_epoch
from app.api.tool_events import bind_tool_event_archive
from app.db import database
from app.db.models import Message
from src.agent.exceptions import ToolContext
from src.agent.tools.groups.retrieval.read_owner_rolling_history import ReadOwnerRollingHistoryTool

_USER = {"anonymous": False, "provider": "local", "api_key": "fixture-owner"}


@pytest.fixture
def owned_history(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'reader.sqlite3'}")
    event.listen(engine, "connect", database._set_sqlite_pragma)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(common, "SessionLocal", factory)
    monkeypatch.setattr(rolling_history_owner_scope, "engine", engine)
    database.Base.metadata.create_all(engine)
    database._ensure_message_source_generation_schema()
    app = FastAPI()
    app.include_router(crud.db_router)
    app.dependency_overrides[current_user_optional] = lambda: _USER

    def temp_db():
        with factory() as conn:
            yield conn

    app.dependency_overrides[database.get_db] = temp_db
    with TestClient(app) as client:
        yield client, factory
    engine.dispose()


def _session(client, sid):
    assert client.post("/api/sessions", json={"id": sid}).status_code == 200
    mode = client.get(f"/api/sessions/{sid}/history-mode").json()["data"]
    assert mode["mode"] == "owner_v1"
    return mode["incarnation_id"]


def _append(client, sid, incarnation, msg_id, body):
    res = client.post(f"/api/sessions/{sid}/messages/append-v1", json={
        "id": msg_id, "role": "user", "content": body,
        "expected_incarnation_id": incarnation,
    })
    assert res.status_code == 200, res.text


def _scope(sid):
    scope = make_compaction_scope(_USER, sid, read_session_delete_epoch(sid))
    assert scope is not None
    return scope


async def _read(sid, args):
    return await ReadOwnerRollingHistoryTool().execute(args, ToolContext(session_id=sid))


async def test_v2_owner_tool_pages_fixed_revision_and_reopens_in_fresh_request(owned_history):
    client, _ = owned_history
    sid, other = "reader-same", "reader-other"
    version = _session(client, sid)
    _session(client, other)
    # The first euro straddles the 8192-byte physical body slice.
    body = ("x" * 8191) + "€硅🐬" + "tail"
    _append(client, sid, version, "a", body)
    _append(client, sid, version, "b", "another owned message")
    first = _scope(sid)
    with bind_tool_event_archive(first), rolling_history_owner_tool_scope(_USER):
        # This mirrors chat entering the TOOL capability first, then starting
        # its own compaction store binding in the outer task.
        with bind_compaction_archive(first), rolling_history_v2_owner_scope(
            _USER, rolling_history_owner_scope.ScopeOrigin.COMPACTION,
        ):
            opened = await _read(sid, {"action": "open"})
            assert opened["available"], opened
            token = opened["snapshot_handle"]
            page = await _read(sid, {"action": "page", "handle": token, "page_limit": 1})
            assert page["available"] and page["untrusted_history"]
            event, = page["events"]
            assert set(event) == {"reference", "event_type", "content_utf8_byte_length",
                                  "has_attachments", "skill_provenance_status"}
            assert event["content_utf8_byte_length"] == len(body.encode())
    assert not (await _read(sid, {"action": "open", "handle": token}))["available"]
    _append(client, sid, version, "c", "newer message must not join the pinned view")

    with bind_tool_event_archive(_scope(other)), rolling_history_owner_tool_scope(_USER):
        assert not (await _read(other, {"action": "open", "handle": token}))["available"]
        assert not (await _read(other, {"action": "chunk", "handle": event["reference"]}))["available"]

    with bind_tool_event_archive(_scope(sid)), rolling_history_owner_tool_scope(_USER):
        assert (await _read(sid, {"action": "open", "handle": token}))["snapshot_handle"] == token
        following = await _read(sid, {"action": "page", "handle": page["next_handle"], "page_limit": 1})
        assert following["available"] and following["next_handle"] is None
        remaining, = following["events"]
        assert remaining["content_utf8_byte_length"] == len("another owned message")
        cursor = None
        fragments = []
        for budget in (8192, 4, 4, 4, 4, 4, 4):
            args = {"action": "chunk", "handle": event["reference"], "byte_budget": budget}
            if cursor is not None:
                args["cursor_handle"] = cursor
            result = await _read(sid, args)
            assert result["available"], result
            fragment = result["event"]["body_chunk"]
            assert len(fragment.encode()) <= budget
            assert result["event"]["start_offset"] == len("".join(fragments).encode())
            fragments.append(fragment)
            cursor = result["next_handle"]
            if cursor:
                assert not (await _read(sid, {
                    "action": "chunk", "handle": remaining["reference"], "cursor_handle": cursor,
                }))["available"]
            else:
                break
        assert "".join(fragments) == body
        assert cursor is None


async def test_v2_nonappend_message_change_invalidates_old_positions(owned_history):
    client, factory = owned_history
    sid = "reader-fence"
    version = _session(client, sid)
    _append(client, sid, version, "rewrite", "original text")
    with bind_tool_event_archive(_scope(sid)), rolling_history_owner_tool_scope(_USER):
        result = await _read(sid, {"action": "open"})
        assert result["available"], result
        token = result["snapshot_handle"]
    with factory.begin() as conn:
        m = conn.get(Message, "rewrite")
        assert m is not None
        m.content = "independent nonappend edit"
    with bind_tool_event_archive(_scope(sid)), rolling_history_owner_tool_scope(_USER):
        assert not (await _read(sid, {"action": "open", "handle": token}))["available"]
        assert not (await _read(sid, {"action": "page", "handle": token}))["available"]
