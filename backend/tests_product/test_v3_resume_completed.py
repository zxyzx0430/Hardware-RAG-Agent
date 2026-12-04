"""Verify the real durable resume producer, persistence and SSE subscriber."""
from collections import Counter

import pytest

from app.api import chat_routes
from app.api.sse import sse_event
from src.agent import hitl_handler, run_events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "outcome", "expected_state", "success", "completed"),
    [
        ("allow", "continue", run_events.RUN_STATUS_COMPLETED, True, True),
        ("deny", "continue", run_events.RUN_STATUS_COMPLETED, True, True),
        ("allow", "new_confirmation", run_events.RUN_STATUS_AWAITING_CONFIRMATION, True, False),
        ("allow", "unresolved_tool", run_events.RUN_STATUS_FAILED, False, False),
        ("allow", "failure", run_events.RUN_STATUS_FAILED, False, False),
    ],
)
async def test_durable_resume_has_one_truthful_terminal(
    monkeypatch, decision, outcome, expected_state, success, completed,
):
    run_id = f"durable-resume-{decision}-{outcome}"
    sid = run_id + "-session"
    monkeypatch.setattr(chat_routes, "read_session_delete_epoch", lambda _sid: "session-epoch")
    monkeypatch.setattr(chat_routes, "read_memory_clear_epoch", lambda: "memory-epoch")

    async def fake_resume(_agent, _config, actual_decision, *_args, **_kwargs):
        assert actual_decision == decision
        if outcome == "failure":
            raise RuntimeError("synthetic resume failure")
        yield sse_event("tool_result", {
            "call_id": "initial-call", "tool": "write_file", "success": decision == "allow",
        })
        if outcome == "new_confirmation":
            yield sse_event("tool_confirm_required", {
                "calls": [{"name": "write_file", "call_id": "next-call", "args": {}}],
                "count": 1,
            })
        elif outcome == "unresolved_tool":
            yield sse_event("tool_call", {"call_id": "unfinished-call", "tool": "write_file"})
        else:
            yield sse_event("text", {"content": "new resume output"})

    monkeypatch.setattr(hitl_handler, "resume_agent_after_user", fake_resume)
    store = run_events.InMemoryRunStore()
    store.create_run({"id": run_id, "session_id": sid, "status": run_events.RUN_STATUS_AWAITING_CONFIRMATION})
    store.append_run_event(run_id, "tool_call", {"call_id": "initial-call", "tool": "write_file"})
    store.append_run_event(run_id, "tool_confirm_required", {"calls": [{"call_id": "initial-call"}]})
    old_done = store.append_run_event(run_id, "done", {
        "success": True, "completed": False, "awaiting_confirmation": True,
    })
    cursor = run_events.resume_subscription_cursor(store, run_id)
    assert cursor == old_done
    store.append_run_event(run_id, "approval_decision", {"decision": decision, "call_id": "initial-call"})
    store.update_run_status(run_id, run_events.RUN_STATUS_RUNNING)
    request = chat_routes.ResumeRequest(
        payload=chat_routes.ChatRequest(
            messages=[chat_routes.ChatMessageSchema(role="user", content="continue")], session_id=sid,
        ),
        run_id=run_id,
        decision=decision,
        call_id="initial-call",
    )
    ctx = chat_routes.ResumeContext(
        agent=object(), config={}, req=request, call_counter=Counter(), model="test-model",
        request_snapshot=chat_routes._ensure_request_tool_context(
            chat_routes.AgentRequestSnapshot(
                session_delete_epoch="session-epoch", memory_clear_epoch="memory-epoch",
            ),
            request.payload, sid,
        ),
    )
    try:
        writer = run_events.start_run_task(
            chat_routes._resume_event_generator_from_ctx(ctx),
            store=store, run_id=run_id, session_id=sid, emit_started=False,
        )
        await writer
        resumed = [
            run_events.decode_sse_frame(frame)
            async for frame in run_events.iterate_run_events(
                run_id, cursor, store=store, stop_on_pause=True,
            )
        ]
        terminal, = [frame for frame in resumed if frame["type"] == "done"]
        assert resumed[-1] == terminal
        assert resumed[0]["type"] == "approval_decision"
        assert all(frame["seq"] > old_done for frame in resumed)
        assert terminal["success"] is success
        assert terminal["completed"] is completed
        assert bool(terminal.get("awaiting_confirmation")) is (outcome == "new_confirmation")
        assert store.get_run(run_id)["status"] == expected_state
        persisted = [row for row in store.list_run_events(run_id) if row["type"] == "done"]
        assert [row["seq"] for row in persisted] == [old_done, terminal["seq"]]
        assert persisted[-1]["payload"]["completed"] is completed
        if outcome == "new_confirmation":
            assert any(frame["type"] == "tool_confirm_required" for frame in resumed)
            assert chat_routes._get_pending_request_snapshot(sid) is not None
        elif outcome in ("failure", "unresolved_tool"):
            assert any(frame["type"] == "error" for frame in resumed)
    finally:
        chat_routes._clear_pending_request_snapshot(sid)
