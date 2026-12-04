"""Product tests for exclusive resume SSE boundaries, outside frozen eval inputs."""
from __future__ import annotations

import asyncio

import pytest

from src.agent import run_events


RUN = "resume-cursor-test"


def _paused_run():
    store = run_events.InMemoryRunStore()
    store.create_run({"id": RUN, "status": run_events.RUN_STATUS_AWAITING_CONFIRMATION})
    store.append_run_event(RUN, "text", {"content": "old first-turn output"})
    store.append_run_event(RUN, "tool_confirm_required", {"calls": []})
    done = store.append_run_event(RUN, "done", {"awaiting_confirmation": True})
    return store, done


@pytest.mark.asyncio
async def test_resume_subscriber_delivers_only_first_new_stream_terminal():
    store, first_pause = _paused_run()
    cursor = run_events.resume_subscription_cursor(store, RUN)
    assert cursor == first_pause

    store.append_run_event(RUN, "text", {"content": "new result"})
    newly_paused = store.append_run_event(RUN, "done", {"awaiting_confirmation": True})
    # A subsequent resume was already persisted before this subscriber opened.
    store.append_run_event(RUN, "text", {"content": "must not cross streams"})
    store.append_run_event(RUN, "done", {"success": True, "completed": True})

    frames = [
        run_events.decode_sse_frame(frame)
        async for frame in run_events.iterate_run_events(
            RUN, cursor, store=store, bus=run_events.RunBus(), stop_on_pause=True,
        )
    ]
    assert [row["type"] for row in frames] == ["text", "done"]
    assert frames[0]["content"] == "new result"
    assert frames[-1]["seq"] == newly_paused


@pytest.mark.asyncio
async def test_resume_cursor_excludes_old_restart_terminal_but_keeps_new_live_result():
    store, first_pause = _paused_run()
    interrupted = store.append_run_event(RUN, "done", {"interrupted": True})
    cursor = run_events.resume_subscription_cursor(store, RUN)
    assert cursor == interrupted > first_pause
    bus = run_events.RunBus()
    stream = run_events.iterate_run_events(
        RUN, cursor, store=store, bus=bus, stop_on_pause=True,
    )
    try:
        event = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)  # Enter live subscription before publishing.
        seq = store.append_run_event(RUN, "text", {"content": "live result"})
        bus.publish(RUN, {"seq": seq, "type": "text", "payload": {"content": "live result"}})
        assert run_events.decode_sse_frame(await asyncio.wait_for(event, 1))["content"] == "live result"
        seq = store.append_run_event(RUN, "done", {"success": True, "completed": True})
        bus.publish(RUN, {"seq": seq, "type": "done", "payload": {"success": True, "completed": True}})
        final = run_events.decode_sse_frame(await asyncio.wait_for(anext(stream), 1))
        assert final["type"] == "done" and final["completed"] is True
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 1)
    finally:
        await stream.aclose()
