"""Exercise the real owner, SQLite, and pre-send compaction paths offline."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api import chat_routes, common, crud, rolling_history_owner_scope
from app.api.compaction_archive import bind_compaction_archive, make_compaction_scope
from app.api.context_events import EventReference, recover_context_event
from app.api.dependencies import current_user_optional
from app.api.session_epoch import read_session_delete_epoch
from app.db import database
from app.db.models import Message, Settings
from tests.structured_summary_support import structured_response

OWNER = {"anonymous": False, "provider": "synthetic", "api_key": "offline-owner"}


@pytest.fixture
def api(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'owner-history.sqlite'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(conn, _record):
        conn.execute("PRAGMA foreign_keys = ON")

    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(common, "SessionLocal", factory)
    monkeypatch.setattr(rolling_history_owner_scope, "engine", engine)
    database.Base.metadata.create_all(engine)
    database._ensure_message_source_generation_schema()
    app = FastAPI()
    app.include_router(crud.db_router)
    app.dependency_overrides[current_user_optional] = lambda: OWNER

    def get_db():
        with factory() as db:
            yield db

    app.dependency_overrides[database.get_db] = get_db
    with TestClient(app) as client:
        yield client, factory
    engine.dispose()


class LocalSummarizer:
    model = "deepseek-chat"
    max_tokens = 1024

    async def chat(self, prompt, **_kwargs):
        return SimpleNamespace(content=structured_response(prompt))


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["legacy", "owner-v1", "damaged-owner-v1"])
async def test_presend_compacts_real_owned_history(api, monkeypatch, caplog, history):
    bootstrapped = history != "legacy"
    client, factory = api
    sid = "compaction-product"
    path = f"/api/sessions/{sid}"
    assert client.post("/api/sessions", json={"id": sid}).status_code == 200

    suffix = "messages"
    append_extras = {}
    if bootstrapped:
        mode = client.get(f"{path}/history-mode")
        assert mode.status_code == 200, mode.json()
        assert mode.json()["data"]["mode"] == "owner_v1"
        append_extras["expected_incarnation_id"] = mode.json()["data"]["incarnation_id"]
        suffix += "/append-v1"

    ids = []
    messages = []
    for i in range(16):
        message_id = f"message-{i:02d}"
        role = "assistant" if i % 2 else "user"
        content = f"Synthetic turn {i}: " + ("context pressure " * 290 if i < 4 else "short")
        message = {"role": role, "content": content}
        response = client.post(
            f"{path}/{suffix}", json=message | {"id": message_id} | append_extras,
        )
        assert response.status_code == 200, response.json()
        ids.append(message_id)
        messages.append(message)

    mode = client.get(f"{path}/history-mode")
    assert mode.json()["data"]["mode"] == ("owner_v1" if bootstrapped else "legacy")
    with factory() as db:
        pointer_count = db.query(Settings).filter(
            Settings.key.endswith("active_branch_pointer"),
        ).count()
        assert pointer_count == int(bootstrapped)

    if history == "damaged-owner-v1":
        # Corrupt only this temporary fixture's metadata. An existing marker
        # with a missing pointer must not be classified as never initialized.
        with factory.begin() as db:
            assert db.query(Settings).filter(Settings.key.endswith("active_branch_pointer")).delete() == 1

    scope = make_compaction_scope(OWNER, sid, read_session_delete_epoch(sid))
    assert scope is not None
    monkeypatch.setattr(chat_routes, "make_client", lambda **_kwargs: LocalSummarizer())
    payload = chat_routes.ChatRequest(
        session_id=sid, messages=[{"role": "user", "content": "Continue."}],
    )
    agent_input = {"messages": messages.copy()}
    source_ids_after = []
    with caplog.at_level("INFO"), bind_compaction_archive(scope):
        with chat_routes._owner_history_scope(scope, OWNER):
            frames = [frame async for frame in chat_routes._check_and_compact_history(
                payload, {}, agent_input,
                SimpleNamespace(token_limit=1800, effective_window=32768),
                allow_compaction=True, verified_history=True,
                source_message_ids=tuple(ids), source_message_ids_out=source_ids_after,
            )]

    assert len(frames) == 1 and '"context_compressing"' in frames[0]
    assert len(agent_input["messages"]) < len(messages)
    assert source_ids_after[0][0] is None
    summary = agent_input["messages"][0]
    assert summary["role"] == "system"
    refs = summary["additional_kwargs"].get("hwrag_context_event_refs", [])
    with factory() as db:
        assert db.query(Message).filter(Message.session_id == sid).count() == len(messages)
    if history == "owner-v1":
        assert refs
        assert recover_context_event(
            scope, EventReference(**refs[0]), authorized=True, byte_budget=8192,
        ) == messages[0]
    else:
        assert not refs
        clean_unset = [
            rec for rec in caplog.records
            if "No active rolling-history head" in rec.getMessage()
        ]
        error_traces = [
            rec for rec in caplog.records
            if rec.name == "src.agent.compact.autocompact" and rec.exc_info
        ]
        assert bool(clean_unset) == (history == "legacy")
        assert bool(error_traces) == (history == "damaged-owner-v1")
