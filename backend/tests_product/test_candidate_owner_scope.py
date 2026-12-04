"""The pre-send compactor must receive the same trusted owner scope as streaming."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

import pyarrow  # Preload the native Arrow dependency before importing the app.
import pytest

from app.api import chat_routes, rolling_revision_store
from app.api.compaction_archive import get_compaction_scope
from app.api.context_events import ContextEventScope
from app.api.rolling_history_owner_scope import RollingHistoryOwnerScopeError, ScopeOrigin
from src.agent import agent_factory
from src.agent.compact import autocompact


@pytest.mark.parametrize("binding_mode", ["owner", "anonymous", "unavailable"])
def test_pre_send_compaction_scopes_only_authenticated_owner(monkeypatch, binding_mode):
    archive = ContextEventScope("test-session", "a" * 32, "b" * 64, "test-epoch")
    user = {"anonymous": False, "provider": "synthetic"}
    owner = None if binding_mode == "anonymous" else user
    bound = ContextVar("synthetic_owner", default=None)
    binding_calls = []

    @contextmanager
    def bind_owner(actual, origin):
        # The existing store binder looks up the trusted archive context on entry.
        assert get_compaction_scope() is archive
        assert actual is user and origin is ScopeOrigin.COMPACTION
        binding_calls.append(actual)
        if binding_mode == "unavailable":
            raise RollingHistoryOwnerScopeError("synthetic unavailable owner scope")
        token = bound.set(actual)
        try:
            yield
        finally:
            bound.reset(token)

    payload = chat_routes.ChatRequest(
        session_id=archive.session_id,
        messages=[{"role": "user", "content": "synthetic question"}],
    )
    snapshot = replace(
        chat_routes._request_snapshot_from_payload(
            payload, "", session_delete_epoch="test-epoch", memory_clear_epoch="test-memory",
        ),
        context_event_scope=archive,
    )

    async def preload(snapshot, _session_id):
        return snapshot, [], True

    async def new_agent(*_args, **_kwargs):
        return object()

    async def return_object(*_args, **_kwargs):
        return object()

    async def no_op(*_args, **_kwargs):
        pass

    async def stream(*_args, **_kwargs):
        assert bound.get() is None
        assert get_compaction_scope() is None
        if False:  # async iterator consumed by the actual route
            yield None

    saw_compaction = []

    async def compact(messages, *_args, **_kwargs):
        assert get_compaction_scope() is archive
        assert bound.get() is (user if binding_mode == "owner" else None)
        saw_compaction.append(True)
        return messages  # The next budget check succeeds; no source persistence needed.

    monkeypatch.setattr(rolling_revision_store, "rolling_history_v2_owner_scope", bind_owner)
    monkeypatch.setattr(chat_routes, "_require_request_snapshot_epochs_current", lambda *_: None)
    monkeypatch.setattr(chat_routes, "_clear_pending_request_snapshot", lambda *_: None)
    monkeypatch.setattr(chat_routes, "_session_context_window", lambda *_: 32768)
    monkeypatch.setattr(chat_routes, "_ensure_skills_runtime", lambda snap: snap)
    monkeypatch.setattr(chat_routes, "_ensure_external_tool_snapshot", lambda snap, *_: snap)
    monkeypatch.setattr(chat_routes, "_ensure_request_tool_context", lambda snap, *_: snap)
    monkeypatch.setattr(chat_routes, "_preload_manual_skills", preload)
    monkeypatch.setattr(chat_routes, "_build_agent_for_payload", new_agent)
    monkeypatch.setattr(chat_routes, "_build_request_writer_binding", lambda *_: object())
    monkeypatch.setattr(chat_routes, "_acquire_request_writer_lease_with_recovery", return_object)
    monkeypatch.setattr(chat_routes, "_release_request_writer_lease_with_recovery", no_op)
    monkeypatch.setattr(agent_factory, "reset_thread_checkpoint_for_writer", no_op)
    monkeypatch.setattr(chat_routes, "_build_compaction_source_message_ids", lambda *_a, **_k: (None,))
    monkeypatch.setattr(chat_routes, "_stream_agent_in_context", stream)
    monkeypatch.setattr(chat_routes, "_run_autocompact", compact)
    monkeypatch.setattr(autocompact, "should_autocompact", lambda *_: not saw_compaction)

    async def consume():
        async for _ in chat_routes._run_agent_stream(
            payload, {"model": "gpt-4o-mini"},
            request_snapshot=snapshot, authenticated_user=owner,
        ):
            pass
        assert bound.get() is None and get_compaction_scope() is None

    asyncio.run(consume())
    assert saw_compaction == [True]
    assert binding_calls == ([] if binding_mode == "anonymous" else [user])
