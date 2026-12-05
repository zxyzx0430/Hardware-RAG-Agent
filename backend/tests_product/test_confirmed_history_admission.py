"""Only sealed, precisely identified and current persisted history is admitted."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.api import chat_routes
from app.api.context_history import assemble_server_history
from app.api.memory_epoch import stage_memory_clear_epoch
from app.db.memory_store import MemoryStore
from src.agent.sse_adapter import _apply_compacted
from tests.compaction_v3_source_support import bind_v3_compaction_owner
from tests.conftest import context_archive_scope
from tests.test_memory_v2_projection import _published_checkpoint


@pytest.mark.asyncio
async def test_later_request_reads_only_exact_current_confirmed_prefix(
    context_archive_scope, monkeypatch,
):
    import src.agent.memory_projection as projection

    factory = context_archive_scope.factory
    store = MemoryStore(session_factory=factory)
    monkeypatch.setattr(projection, "_default_store", lambda: store)
    async with _published_checkpoint(context_archive_scope, monkeypatch) as (
        owner, scope, graph, config, original, compacted,
    ):
        state = {"agent": graph, "config": config}
        assert await _apply_compacted(state, original, compacted)
        assert state["memory_projection_status"] == "projected"

        next_scope = replace(scope, request_id="3" * 32)
        next_snapshot = chat_routes.AgentRequestSnapshot(
            business_session_id=scope.session_id,
            request_id=next_scope.request_id,
            context_event_scope=next_scope,
            principal_hash=scope.principal_hash,
            session_delete_epoch=scope.session_epoch,
            memory_clear_epoch="",
        )
        assembled = assemble_server_history(
            scope.session_id, owner,
            [SimpleNamespace(role="user", content="A new, transient question")],
            normalize_content=lambda content: content,
        )
        assert assembled is not None
        incoming = list(assembled.messages)
        latest = incoming[-1]
        ids = assembled.source_message_ids

        async def admit(snapshot, source_ids):
            with bind_v3_compaction_owner(owner, next_scope):
                return await chat_routes._admit_published_history(
                    snapshot, None, incoming, source_message_ids=source_ids,
                    verified_source_ids=True, require_current_projection=True,
                )

        admitted, new_ids = await admit(next_snapshot, ids)
        assert admitted[0]["additional_kwargs"] == compacted[0].additional_kwargs
        assert len(admitted) < len(incoming)
        assert admitted[-1] is latest
        assert new_ids[0] is None

        unmatched, _ = await admit(next_snapshot, ("another-source-id", *ids[1:]))
        assert unmatched is incoming

        with factory.begin() as db:
            stage_memory_clear_epoch(db, datetime.now(timezone.utc))
        after_clear, _ = await admit(next_snapshot, ids)
        assert after_clear is incoming
