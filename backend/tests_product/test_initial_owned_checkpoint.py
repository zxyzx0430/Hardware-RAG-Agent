"""Exact SQLite acknowledgement for initial compaction of real owned history."""
import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from src.agent.agent_factory import build_agent_config
from src.agent.compact.autocompact import autocompact_messages
from src.agent.compact.checkpoint_publish import (
    _mint_initial_publication,
    _validate_initial_provenance,
    publish_initial_request_context,
)
from src.agent.middleware.token_counter_middleware import token_counter_middleware
from tests.compaction_v3_source_support import bind_v3_compaction_owner, seed_v3_message_sources
from tests.conftest import context_archive_scope
from tests.test_memory_v2_projection import _SummaryClient


@pytest.mark.asyncio
async def test_initial_factory_graph_exact_sqlite_ack_and_reopen(context_archive_scope, monkeypatch, tmp_path):
    original = [
        HumanMessage(content=f"History item {i}: " + "x" * 1200)
        for i in range(14)
    ]
    owner, scope, ids = seed_v3_message_sources(context_archive_scope, monkeypatch, original)
    config = build_agent_config(scope.session_id, request_id=scope.request_id)
    path = str(tmp_path / "checkpoints.sqlite")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        await saver.setup()
        agent = create_agent(
            FakeMessagesListChatModel(responses=[AIMessage(content="synthetic terminal")]),
            middleware=(token_counter_middleware,), checkpointer=saver,
        )
        assert _mint_initial_publication(agent, create_agent, token_counter_middleware)
        assert _validate_initial_provenance(agent)
        defaults = agent.config
        agent.config = {**defaults, "metadata": {"ls_integration": "changed"}}
        assert not _validate_initial_provenance(agent)
        agent.config = defaults
        assert _validate_initial_provenance(agent)
        with bind_v3_compaction_owner(owner, scope):
            candidate = await autocompact_messages(
                original, _SummaryClient(), context_window=32768,
                source_message_ids=ids, token_threshold=1,
            )
            assert len(candidate) < len(original)
            result = await publish_initial_request_context(agent, config, scope, original, candidate)
        assert result.status == "APPLIED", result.reason
        assert result.receipt_status == "CONFIRMED"
        assert result.execution_config is not None
        assert result.applied_config == result.save_ack_config
        completed = await agent.ainvoke(None, result.execution_config)
        assert len(completed["messages"]) == len(candidate) + 1
        assert completed["messages"][0].content == candidate[0].content
        assert completed["messages"][-1].content == "synthetic terminal"
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        await saver.setup()
        checkpoint = await saver.aget_tuple(result.save_ack_config)
        assert checkpoint is not None
        assert checkpoint.checkpoint["id"] == result.save_ack_config["configurable"]["checkpoint_id"]
