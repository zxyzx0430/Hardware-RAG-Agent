"""Use the real chat route stream, holding only model I/O in fixtures."""
from dataclasses import replace
from pathlib import Path
import json
import shutil

import pytest
import httpx
from fastapi import FastAPI
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeListChatModel, FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.api import chat_routes
from app.api.dependencies import current_user
from app.db.memory_store import MemoryStore
from app.db.run_store import RunStore, RuntimeRunStore
from src.agent import agent_factory, context_guard, memory_projection, skill_runtime
from src.agent.compact.checkpoint_publish import _mint_initial_publication
from src.agent.middleware.token_counter_middleware import token_counter_middleware
from src.agent.agent_factory import build_agent_config
from src.agent.tools.groups.file_ops.write_file import WriteFileTool
from src.skills.repository import SkillRepository
from tests.compaction_v3_source_support import seed_v3_message_sources
from tests.conftest import context_archive_scope
from tests.test_memory_v2_projection import _SummaryClient


class _PausingModel(FakeMessagesListChatModel):
    def bind_tools(self, *_args, **_kwargs):
        return self

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        old = self._generate(messages, stop=stop, run_manager=run_manager, **kwargs).generations[0].message
        chunks = [{"id": call["id"], "name": call["name"], "args": json.dumps(call["args"]),
                   "index": idx, "type": "tool_call_chunk"} for idx, call in enumerate(old.tool_calls)]
        yield ChatGenerationChunk(message=AIMessageChunk(
            content=old.content, tool_call_chunks=chunks, chunk_position="last",
        ))


@pytest.mark.asyncio
@pytest.mark.parametrize("skills_mode,restart_pause,wire_pressure", [
    ("off", False, False), ("off", True, False),
    ("auto", False, False), ("auto", True, False),
    ("auto", False, 65536),
    ("auto", False, 32768),
])
async def test_owned_chat_compacts_and_continues_from_confirmed_initial_save(
    context_archive_scope, monkeypatch, tmp_path, restart_pause, skills_mode, wire_pressure,
):
    earlier = [HumanMessage(content=f"Long turn {i}: " + ("board " * 800 if i < 4 else "short"))
               for i in range(15)]
    if wire_pressure:
        earlier = [HumanMessage(content=f"History fixture {i}. " + " history datum" * (131 if i < 12 else 161))
                   for i in range(21)]
    owner, scope, ids = seed_v3_message_sources(context_archive_scope, monkeypatch, earlier)
    model_name = "gpt-4o-mini" if wire_pressure else "deepseek-chat"
    payload = chat_routes.ChatRequest(
        messages=[{"role": "user", "content": "Continue from prior steps."}],
        history_mode="server", session_id=scope.session_id, use_agent=True, skills_mode=skills_mode,
    )
    bundled = Path(__file__).resolve().parents[2] / ".agents" / "skills" / "hardware-profile"
    fixture_catalog = tmp_path / "skills"
    shutil.copytree(bundled, fixture_catalog / "hardware-profile")
    skill_doc = fixture_catalog / "hardware-profile" / "SKILL.md"
    original_skill_doc = skill_doc.read_text(encoding="utf-8")
    repository = SkillRepository(fixture_catalog)
    assert [item.id for item in repository.snapshot_skills()] == ["hardware-profile"]
    build_skills_runtime = skill_runtime.build_skills_runtime
    monkeypatch.setattr(skill_runtime, "build_skills_runtime", lambda mode, ids: build_skills_runtime(
        mode, ids, repository=repository,
    ))
    run_store = RuntimeRunStore(RunStore(context_archive_scope.factory))
    monkeypatch.setattr(chat_routes, "_resolve_run_store", lambda: run_store)
    monkeypatch.setattr(chat_routes, "_resolve_bound_workspace", lambda *_: str(tmp_path))
    monkeypatch.setattr(chat_routes, "resolve_credentials", lambda *_: {
        "model": model_name, "provider": "openai", "api_key": "fixture", "base_url": "",
    })
    monkeypatch.setattr(chat_routes, "resolve_long_term_memory", lambda *_: "")
    async def no_provider_probe(*_):
        return None
    monkeypatch.setattr(chat_routes, "_resolve_reasoning_effort", no_provider_probe)
    store = MemoryStore(session_factory=context_archive_scope.factory)
    monkeypatch.setattr(memory_projection, "_default_store", lambda: store)
    db_path = tmp_path / "chat-checkpoints.sqlite"
    monkeypatch.setattr(agent_factory, "_SQLITE_CHECKPOINT_PATH", db_path)
    monkeypatch.setattr(chat_routes, "make_client", lambda **_: _SummaryClient())
    if wire_pressure:
        budget = context_guard.resolve_context_budget(model_name, wire_pressure)
        monkeypatch.setattr(chat_routes, "_session_context_window", lambda *_: wire_pressure)
    else:
        budget = context_guard.resolve_context_budget(model_name, 32768, 1024)
        monkeypatch.setattr(context_guard, "resolve_context_budget", lambda *_: replace(budget, token_limit=2200))
    monkeypatch.setattr(chat_routes, "_ensure_external_tool_snapshot", lambda snapshot, *_: snapshot)
    async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
        await saver.setup()
        monkeypatch.setattr(agent_factory, "_global_checkpointer", saver)
        monkeypatch.setattr(agent_factory, "_writer_lifecycle_saver", None)
        monkeypatch.setattr(agent_factory, "_writer_lifecycle_registry", None)
        controlled_calls = []
        if wire_pressure == 32768:
            async def no_summary(*_, **__):
                pytest.fail("No summary should be requested when the unchanged fixed envelope is too large")
            monkeypatch.setattr(chat_routes, "_run_autocompact", no_summary)
        @tool("write_file")
        def fixture_tool(path: str, content: str) -> str:
            """Capture a synthetic local write after its approved dispatch."""
            controlled_calls.append((path, content))
            return "test fixture recorded"
        model = (
            _PausingModel(responses=[
                AIMessage(content="", tool_calls=[{"id": "safe-test-call", "name": "write_file", "args": {"path": "approval.txt", "content": "fixture"}}]),
                AIMessage(content="continued from summary"),
            ])
            if restart_pause else FakeListChatModel(responses=["continued from summary"])
        )
        graph = create_agent(
            model, checkpointer=saver, middleware=(token_counter_middleware,),
            tools=[fixture_tool] if restart_pause else [],
            interrupt_before=["tools"] if restart_pause else [],
        )
        agent_factory._register_factory_graph(graph, saver)
        if wire_pressure:
            from langchain_core.utils.function_calling import convert_to_openai_tool
            from src.agent.prompts import append_skills_context, build_system_prompt
            from src.agent.reasoning_chat import _guard_provider_payload
            from src.agent.request_budget import estimated_messages_tokens
            from src.agent.exceptions import ContextLimitError

            auto_runtime = skill_runtime.build_skills_runtime("auto", None)
            full_tools = agent_factory.build_tools(payload, skills_runtime=auto_runtime)
            tool_wire = [convert_to_openai_tool(tool) for tool in full_tools]
            system = append_skills_context(
                build_system_prompt(), "auto", catalog=auto_runtime.catalog(), manual_skills=[],
            )
            fixed_cost = agent_factory.estimate_agent_fixed_wire_tokens(system, full_tools)
            setattr(graph, agent_factory._AGENT_FIXED_WIRE_ATTR, fixed_cost)
            if wire_pressure == 65536:
                assert 0 < budget.token_limit - fixed_cost < estimated_messages_tokens(earlier) < budget.token_limit
            else:
                assert fixed_cost >= budget.token_limit
            wire = {
                "model": model_name, "tools": tool_wire,
                "messages": [{"role": "system", "content": system},
                             *chat_routes._langchain_messages_to_dicts(earlier)],
            }
            with pytest.raises(ContextLimitError):
                _guard_provider_payload(wire, wire_pressure)
        assert _mint_initial_publication(graph, create_agent, token_counter_middleware)

        async def build_agent(*_, **kw):
            runtime = kw["request_snapshot"].skills_runtime
            assert runtime.mode == skills_mode
            assert len(runtime.snapshots) == int(skills_mode == "auto")
            if restart_pause:
                kw["request_snapshot"].tool_context.request_tools["write_file"] = WriteFileTool()
            return graph

        monkeypatch.setattr(chat_routes, "_build_agent_for_payload", build_agent)
        app = FastAPI()
        app.include_router(chat_routes.router)
        app.dependency_overrides[current_user] = lambda: owner
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/chat", json=payload.model_dump(mode="json", exclude_none=True))
            assert response.status_code == 200, response.text
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            run_id = response.headers["x-run-id"]
            if wire_pressure == 32768:
                assert not any(event["type"] == "context_compressing" for event in events)
                error, = [event for event in events if event["type"] == "error"]
                assert error["code"] == "CONTEXT_LIMIT"
                assert str(fixed_cost) in error["detail"]
                assert str(budget.token_limit) in error["detail"]
                assert run_store.get_run(run_id)["status"] == "failed"
                assert store.latest_snapshot(scope.session_id) is None
                return
            assert any(event["type"] == "context_compressing" for event in events)
            if restart_pause:
                assert controlled_calls == []
                assert run_store.get_run(run_id)["status"] == "awaiting_confirmation", events
                stored = run_store.get_latest_request_snapshot(run_id)
                assert stored is not None
                assert "_host_graph_request_id" in stored["payload_json"]
                assert "_host_skill_catalog_sha256" in stored["payload_json"]
                chat_routes._clear_pending_request_snapshot(scope.session_id)
                run_store.mark_interrupted_runs()
                approval = {"run_id": run_id, "call_id": "safe-test-call", "decision": "allow"}
                if skills_mode == "auto":
                    skill_doc.write_text(original_skill_doc + "\nBenign fixture revision.\n", encoding="utf-8")
                    refused = await client.post("/api/agent-sandbox/resume", json=approval)
                    assert refused.status_code == 409, refused.text
                    assert controlled_calls == []
                    assert run_store.list_pending_approvals(run_id, status="pending")
                    skill_doc.write_text(original_skill_doc, encoding="utf-8")
                resumed = await client.post("/api/agent-sandbox/resume", json=approval)
                assert resumed.status_code == 200, resumed.text
                events = [json.loads(line[6:]) for line in resumed.text.splitlines() if line.startswith("data: ")]
                assert controlled_calls == [("approval.txt", "fixture")]
            assert "continued from summary" in "".join(event.get("content", "") for event in events)
            assert any(event["type"] == "done" and event["completed"] is True for event in events)
        run = run_store.get_run(run_id)
        assert run["session_id"] == scope.session_id
        assert run["status"] == "completed"
        assert run["thread_id"].startswith("hwrag-request:")
        config = build_agent_config(scope.session_id, request_id=run["thread_id"].split(":", 1)[1])
        observed = await graph.aget_state(config)
        assert len(observed.values["messages"]) < len(earlier) + (4 if restart_pause else 2)
        assert observed.values["messages"][0].type == "system"
        assert "hwrag_context_checkpoint" in observed.values["messages"][0].additional_kwargs
        if wire_pressure:
            wire["messages"] = [{"role": "system", "content": system}, *(
                {"role": "assistant" if message.type == "ai" else "system" if message.type == "system" else "user",
                 "content": message.content} for message in observed.values["messages"][:-1]
            )]
            _guard_provider_payload(wire, 65536)
    projected = store.latest_snapshot(scope.session_id, memory_epoch="", delete_epoch=scope.session_epoch)
    assert projected is not None
    assert projected["principal_hash"] == scope.principal_hash


def test_auto_plain_history_requires_exact_unspent_native_catalog():
    from src.skills.repository import SkillSnapshot

    item = SkillSnapshot(
        id="synthetic-skill", name="Synthetic fixture", description="Pinned test package.",
        content_hash="a" * 64, format="skill-md", compatibility_status="compatible",
        source=(), issues=(),
    )
    runtime = skill_runtime.SkillsRuntime("auto", (item,))
    base = chat_routes.AgentRequestSnapshot(skills_mode="auto", skills_runtime=runtime)
    # Refuse even if the caller's dataclass missed copying the catalog.
    assert not chat_routes._supports_plain_history_publication(base)
    pinned = replace(base, skill_snapshots=(item,))
    assert chat_routes._supports_plain_history_publication(pinned)
    assert not chat_routes._supports_plain_history_publication(
        replace(pinned, skill_snapshots=(replace(item, description="Changed fixture metadata"),)),
    )
    assert not chat_routes._supports_plain_history_publication(replace(pinned, skill_ids=(item.id,)))
    assert not chat_routes._supports_plain_history_publication(replace(pinned, skills_mode="manual"))
    runtime._consumed_bytes = 1
    assert not chat_routes._supports_plain_history_publication(pinned)
    empty = replace(base, skills_runtime=skill_runtime.SkillsRuntime("auto", ()))
    assert chat_routes._supports_plain_history_publication(empty)
    assert not chat_routes._supports_plain_history_publication(replace(empty, skill_install_tool=object()))
    assert not chat_routes._supports_plain_history_publication(replace(empty, skills_context=({"synthetic": True},)))
