"""The actual graph and file dispatcher produce a paired resume receipt."""
from collections import Counter
import json
from types import SimpleNamespace

from langchain_core.messages import ToolMessage
from langgraph.graph import END, START, MessagesState, StateGraph
import pytest

from src.agent.approval_dispatch import bind_approved_dispatch
from src.agent.core.toolkit.tool_router import ToolRouter
from src.agent.exceptions import ToolContext
from src.agent.request_context import activate_tool_context
from src.agent.sse_adapter import _agent_stream_modes, _convert_chunk_to_sse
from src.agent.tools.groups.file_ops.write_file import WriteFileTool


def _payloads(frame):
    return [
        json.loads(line[6:]) for line in (frame or "").splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "approved_id", "mode", "args"), [
    ("allow", "call-approved", "default", {"path": "note.txt", "content": "approved text"}),
    ("auto", None, "acceptEdits", {"path": "note.txt", "content": "approved text"}),
    ("invalid", "call-approved", "default", {"path": "note.txt"}),
    ("policy_denied", "call-approved", "plan", {"path": "note.txt", "content": "approved text"}),
])
async def test_real_graph_write_and_paired_approval_receipt(tmp_path, scenario, approved_id, mode, args):
    call_id = "call-approved"
    ctx = ToolContext(
        permission_mode=mode,
        workspace_root=str(tmp_path),
        decision_source="user_allow" if approved_id else "auto_allow",
    )
    spec = WriteFileTool()
    audit = []
    router = ToolRouter(SimpleNamespace(record=audit.append))

    async def dispatch(_state):
        result = await router.dispatch(
            call_id, "write_file", args, ctx,
            decision_source=ctx.decision_source, tool_spec=spec,
        )
        return {"messages": [ToolMessage(
            content=json.dumps(result), name="write_file", tool_call_id=call_id,
        )]}

    graph = StateGraph(MessagesState)
    graph.add_node("tools", dispatch)
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    app = graph.compile()
    state = {"step_index": 0, "token_limit": 1_000_000}
    pending = {}
    frames = []
    with activate_tool_context(ctx), bind_approved_dispatch(approved_id):
        async for stream_mode, chunk in app.astream({"messages": []}, stream_mode=_agent_stream_modes()):
            frames.extend(_payloads(await _convert_chunk_to_sse(
                stream_mode, chunk, Counter(), pending, state,
            )))
    path = tmp_path / "note.txt"
    calls = [event for event in frames if event["type"] == "tool_call"]
    results = [event for event in frames if event["type"] == "tool_result"]
    assert len(results) == len(audit) == 1
    if scenario == "allow":
        call, = calls
        assert call["phase"] == "execution"
        assert call["decision_source"] == "user_allow"
        assert call["call_id"] == results[0]["call_id"] == call_id
        assert call["args"] == args
        assert frames.index(call) < frames.index(results[0])
    else:
        assert calls == []
    if scenario in {"allow", "auto"}:
        assert path.read_text() == args["content"]
        assert results[0]["success"] is True
    else:
        assert not path.exists()
        assert results[0]["success"] is False


@pytest.mark.asyncio
async def test_tool_proposal_and_execution_share_one_activity_id():
    from langchain_core.messages import AIMessage
    from src.agent.approval_dispatch import ApprovedDispatch
    from src.agent.sse_adapter import _emit_tool_calls_from_message

    call = {"name": "write_file", "id": "same-call", "args": {"path": "note.txt", "content": "text"}}
    parts = []
    _emit_tool_calls_from_message(
        parts,
        AIMessage(content="", tool_calls=[call]),
        Counter(), {}, {"step_index": 0},
    )
    proposed, = _payloads(parts[0])
    assert (proposed["type"], proposed["phase"]) == ("tool_call", "proposal")

    state = {"step_index": 0}
    with bind_approved_dispatch(call["id"]):
        dispatched = ApprovedDispatch(call["id"], call["name"], call["args"], "medium", 100.)
        execution = await _convert_chunk_to_sse("custom", dispatched, Counter(), {}, state)
        assert await _convert_chunk_to_sse("custom", dispatched, Counter(), {}, state) is None
    executed, = _payloads(execution)
    assert (executed["type"], executed["phase"]) == ("tool_call", "execution")
    assert proposed["call_id"] == executed["call_id"] == call["id"]
