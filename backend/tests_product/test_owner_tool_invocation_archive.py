"""Real dispatch captures exact bounded args for the current owner, never replay."""
from contextlib import contextmanager
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import tool_invocation_archive as archive
from app.api.tool_observations import (
    _canonical_json, _session_epoch_key, make_tool_observation_scope, purge_session_observations,
)
from app.db.models import Base, Session, SessionIncarnation, SessionOwnerBinding, Settings
from app.db.run_store import RunStore, RuntimeRunStore
from src.agent import run_events, writer_bridge
from src.agent.core.toolkit import tool_router
from src.agent.exceptions import ToolContext
from src.agent.request_context import activate_tool_context
from src.agent.run_events import new_run_id
from src.agent.tools.groups.file_ops import ReadFileTool

OWNER = "a" * 64
OTHER = "b" * 64
EPOCH = "c" * 32
SID = "owner-archive-session"
REQUEST = "d" * 32
LATER = "e" * 32
INCARNATION = "f" * 32
CALL = "real-read-1"


@pytest.fixture
def harness(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "archive.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def db():
        with factory.begin() as opened:
            yield opened

    with db() as opened:
        opened.add_all([
            Session(id=SID),
            SessionIncarnation(id=INCARNATION),
            SessionOwnerBinding(
                session_id=SID, owner_principal_hash=OWNER, incarnation_id=INCARNATION,
            ),
            Settings(key=_session_epoch_key(SID), value=EPOCH),
        ])
    monkeypatch.setattr(archive, "get_db_ctx", db)
    monkeypatch.setattr(writer_bridge, "current_scope", lambda: SimpleNamespace(epoch=EPOCH))
    monkeypatch.setattr(tool_router, "_archive_tool_observation", lambda *args: None)
    scope = make_tool_observation_scope(OWNER, SID, REQUEST, EPOCH)
    ctx = ToolContext(
        session_id=SID, run_id=new_run_id(),
        workspace_root=str(tmp_path), tool_observation_scope=scope,
    )
    store = RunStore(factory)
    store.create_run(SID, run_id=ctx.run_id)
    monkeypatch.setattr(run_events, "get_run_store", lambda: RuntimeRunStore(store))
    router = tool_router.ToolRouter(SimpleNamespace(record=Mock()))
    yield db, ctx, router
    engine.dispose()


async def read(router, ctx, payload, *, bind=True, call_id=CALL):
    spec = ReadFileTool()
    with activate_tool_context(ctx):
        if not bind:
            return await router.dispatch(call_id, spec.name, payload, ctx, tool_spec=spec)
        with writer_bridge.bind_request_identity(SID, REQUEST, EPOCH):
            return await router.dispatch(call_id, spec.name, payload, ctx, tool_spec=spec)


@pytest.mark.asyncio
async def test_exact_cross_turn_readback_remains_available_after_source_deleted(tmp_path, harness):
    db, ctx, router = harness
    path = tmp_path / "board-notes.txt"
    path.write_text("sensor pin D2")
    args = {"path": path.name, "offset": 0, "limit": 1}
    dispatched = await read(router, ctx, args)
    assert dispatched["success"] is True
    path.unlink()
    later = make_tool_observation_scope(OWNER, SID, LATER, EPOCH)
    listing, = archive.list_archived_invocations(later)
    assert "args" not in listing and "envelope" not in listing
    assert dispatched["metadata"]["hwrag_tool_invocation_ref"] == listing["reference"]
    assert "hwrag_tool_observation_ref" not in dispatched["metadata"]
    record = archive.read_archived_invocation(later, listing["reference"])
    assert record["args"] == args
    assert record["envelope"]["output"] == "sensor pin D2"
    assert (record["run_id"], record["request_id"], record["call_id"]) == (ctx.run_id, REQUEST, CALL)
    assert record["body_bytes"] == len(_canonical_json(record["envelope"]).encode("utf-8"))
    other_owner = make_tool_observation_scope(OTHER, SID, LATER, EPOCH)
    assert archive.read_archived_invocation(other_owner, listing["reference"]) is None
    assert archive.list_archived_invocations(other_owner) == []
    with db() as opened:
        record_row = opened.query(Settings).filter(Settings.key.startswith(archive._PREFIX, autoescape=True)).one()
        altered = json.loads(record_row.value)
        altered["args_json"] = _canonical_json({"path": "replacement.txt"})
        record_row.value = _canonical_json(altered)
    assert archive.read_archived_invocation(later, listing["reference"]) is None
    assert archive.list_archived_invocations(later) == []


@pytest.mark.asyncio
async def test_ledger_retry_returns_original_and_does_not_create_new_archive(tmp_path, harness):
    _, ctx, router = harness
    file = tmp_path / "field-notes.txt"
    file.write_text("first evidence")
    args = {"path": file.name}
    assert (await read(router, ctx, args))["success"] is True
    first, = archive.list_archived_invocations(ctx.tool_observation_scope)
    file.write_text("different result")
    retried = await read(router, ctx, args)
    assert retried["output"] == "first evidence"
    assert retried["metadata"]["idempotent_replay"] is True
    again, = archive.list_archived_invocations(ctx.tool_observation_scope)
    assert again == first
    assert archive.read_archived_invocation(
        ctx.tool_observation_scope, first["reference"],
    )["envelope"]["output"] == "first evidence"


@pytest.mark.asyncio
async def test_archive_gate_excludes_unbound_and_sensitive_evidence(tmp_path, harness):
    _, ctx, router = harness
    source = tmp_path / "ordinary.txt"
    source.write_text("plain text")
    denied_or_unbound = await read(router, ctx, {"path": source.name}, bind=False)
    assert denied_or_unbound["metadata"]["call_id"] == CALL
    assert archive.list_archived_invocations(ctx.tool_observation_scope) == []
    source.write_text("token: test-not-a-real-credential")
    sensitive_result = await read(router, ctx, {"path": source.name}, call_id="credential-output")
    assert sensitive_result["success"] is True
    assert "hwrag_tool_invocation_ref" not in sensitive_result["metadata"]
    assert archive.list_archived_invocations(ctx.tool_observation_scope) == []
    sensitive = tmp_path / "token.txt"
    sensitive.write_text("ordinary contents")
    assert (await read(router, ctx, {"path": sensitive.name}, call_id="sensitive-filename"))["success"] is True
    assert archive.list_archived_invocations(ctx.tool_observation_scope) == []


@pytest.mark.asyncio
async def test_retired_incarnation_and_delete_epoch_deny_and_purge_new_archive(tmp_path, harness):
    db, ctx, router = harness
    source = tmp_path / "field-notes.txt"
    source.write_text("notes")
    assert (await read(router, ctx, {"path": source.name}))["success"] is True
    listing, = archive.list_archived_invocations(ctx.tool_observation_scope)
    with db() as opened:
        replacement = "1" * 32
        opened.add(SessionIncarnation(id=replacement))
        opened.get(SessionOwnerBinding, SID).incarnation_id = replacement
        opened.get(Settings, _session_epoch_key(SID)).value = "2" * 32
    assert archive.read_archived_invocation(ctx.tool_observation_scope, listing["reference"]) is None
    replacement_scope = make_tool_observation_scope(OWNER, SID, LATER, "2" * 32)
    assert archive.list_archived_invocations(replacement_scope) == []
    assert archive.read_archived_invocation(replacement_scope, listing["reference"]) is None
    with db() as opened:
        assert purge_session_observations(opened, SID) == 1
        assert opened.query(Settings).filter(Settings.key.startswith(archive._PREFIX, autoescape=True)).count() == 0


@pytest.mark.asyncio
async def test_stale_inflight_dispatch_cannot_publish_across_delete_epoch(tmp_path, harness, monkeypatch):
    db, ctx, router = harness
    source = tmp_path / "safe-notes.txt"
    source.write_text("original response")
    execute = ReadFileTool.execute

    async def read_then_retire(spec, args, active):
        result = await execute(spec, args, active)
        with db() as opened:
            opened.get(Settings, _session_epoch_key(SID)).value = "3" * 32
        return result

    monkeypatch.setattr(ReadFileTool, "execute", read_then_retire)
    assert (await read(router, ctx, {"path": source.name}))["success"] is True
    with db() as opened:
        assert opened.query(Settings).filter(Settings.key.startswith(archive._PREFIX, autoescape=True)).count() == 0
