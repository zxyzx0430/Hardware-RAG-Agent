"""Complete native parallel batches keep every proposal/result paired in SSE."""

import asyncio
from collections import Counter
import json

from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
import pytest

from src.agent.sse_adapter import _convert_chunk_to_sse


@pytest.mark.asyncio
async def test_native_parallel_read_batch_emits_every_call_and_result_once(tmp_path):
    file_names = ("north.txt", "south.txt", "west.txt", "east.txt", "center.txt")
    for index, file_name in enumerate(file_names):
        (tmp_path / file_name).write_text(f"source row {index}", encoding="utf-8")
    entered = []
    all_entered = asyncio.Event()

    @tool
    async def read_fixture(file_name: str) -> str:
        """Read one named synthetic fixture file."""
        assert file_name in file_names
        entered.append(file_name)
        if len(entered) == len(file_names):
            all_entered.set()
        # This barrier establishes truly parallel execution, not merely five
        # consecutive tool calls grouped in one fake SSE update.
        await asyncio.wait_for(all_entered.wait(), timeout=3)
        return (tmp_path / file_name).read_text(encoding="utf-8")

    calls = [
        {"name": read_fixture.name, "id": f"call-{index}", "args": {"file_name": file_name}}
        for index, file_name in enumerate(file_names)
    ]
    graph = StateGraph(MessagesState)
    graph.add_node("model", lambda _state: {"messages": [AIMessage(content="", tool_calls=calls)]})
    graph.add_node("tools", ToolNode([read_fixture]))
    graph.add_edge(START, "model")
    graph.add_edge("model", "tools")
    graph.add_edge("tools", END)
    agent = graph.compile()
    state = {"step_index": 0, "token_limit": 1_000_000}
    call_counter = Counter()
    call_start_time = {}
    received = []
    async for mode, chunk in agent.astream({"messages": []}, stream_mode=["messages", "updates"]):
        frame = await _convert_chunk_to_sse(mode, chunk, call_counter, call_start_time, state)
        received.extend(json.loads(line[6:]) for line in (frame or "").splitlines() if line.startswith("data: "))

    assert Counter(entered) == Counter(file_names)
    expected_ids = {call["id"] for call in calls}
    proposals = [e for e in received if e["type"] == "tool_call"]
    results = [e for e in received if e["type"] == "tool_result"]
    assert Counter(e["call_id"] for e in proposals) == Counter(expected_ids)
    assert Counter(e["call_id"] for e in results) == Counter(expected_ids)
    assert {e["call_id"]: e["args"] for e in proposals} == {c["id"]: c["args"] for c in calls}
    assert all(e["phase"] == "proposal" for e in proposals)
    for result in results:
        proposal = next(e for e in proposals if e["call_id"] == result["call_id"])
        assert received.index(proposal) < received.index(result)
        expected_index = file_names.index(proposal["args"]["file_name"])
        assert result["result"]["output"] == f"source row {expected_index}"
    assert call_counter[read_fixture.name] == len(file_names)
    assert not call_start_time
    assert not state["pending_tool_calls"]
