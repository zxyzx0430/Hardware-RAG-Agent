"""A-1: resume replay must not stop at the pause ``done``.

The defect: a run persists a ``done`` (``awaiting_confirmation``) when the
agent pauses for HITL approval, then persists further events (approval
decision, executed tool result, final ``done``) after the approval resumes it.
``iterate_run_events`` used to return on any ``done``, so a resume stream
replayed from seq 0 truncated at the pause and a reattaching client never saw
the result. These tests pin the corrected terminal predicate and an end-to-end
replay over a paused-then-resumed run.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from src.agent import run_events


def _done(*, awaiting: bool = False) -> dict[str, Any]:
    payload = {"type": "done", "success": True, "completed": not awaiting}
    if awaiting:
        payload["awaiting_confirmation"] = True
    return {"type": "done", "payload": payload}


def _text(content: str) -> dict[str, Any]:
    return {"type": "text", "payload": {"type": "text", "content": content}}


@pytest.mark.parametrize(
    ("event", "terminal"),
    [
        (_done(awaiting=True), False),      # pause done → keep replaying
        (_done(awaiting=False), True),      # real done → stop
        (_text("hi"), False),               # non-done → keep replaying
        ({"type": "done"}, True),           # missing payload → treat as terminal
        ({"type": "done", "payload": "x"}, True),  # malformed payload → terminal
    ],
)
def test_replay_terminal_predicate(event, terminal):
    assert run_events._is_replay_terminal(event) is terminal


class _Store:
    """Minimal RunStore double: fixed event list + terminal run status."""

    def __init__(self, events, status="completed"):
        self._events = [dict(event, seq=index + 1) for index, event in enumerate(events)]
        self._status = status

    def list_run_events(self, run_id, after_seq=0):
        return [dict(event) for event in self._events if event["seq"] > after_seq]

    def get_run(self, run_id):
        return {"id": run_id, "status": self._status}


def _frame_types(frames):
    """Extract event types from SSE frames that may carry an ``id:`` line."""
    types = []
    for frame in frames:
        data_lines = [
            line[len("data: "):]
            for line in frame.splitlines()
            if line.startswith("data: ")
        ]
        assert data_lines, frame
        types.append(json.loads(data_lines[-1]).get("type"))
    return types


def test_resume_replay_reads_past_pause_done_to_the_real_terminal():
    """A paused-then-completed run must replay every post-approval event."""
    store = _Store(
        [
            {"type": "tool_confirm_required", "payload": {"type": "tool_confirm_required"}},
            _done(awaiting=True),                        # seq 2 pause
            {"type": "approval_decision", "payload": {"type": "approval_decision"}},
            {"type": "tool_result", "payload": {"type": "tool_result"}},
            _text("done"),
            _done(awaiting=False),                       # seq 6 real terminal
        ],
        status="completed",
    )

    async def run():
        bus = run_events.get_run_bus()
        return [frame async for frame in run_events.iterate_run_events(
            "r_test", 0, store=store, bus=bus,
        )]

    frames = asyncio.run(run())
    types = _frame_types(frames)
    # Must include the post-approval events AND the final done.
    assert types.count("done") == 2
    assert types[-1] == "done"
    assert "approval_decision" in types and "tool_result" in types


def test_replay_stops_at_a_real_done():
    store = _Store([_text("hi"), _done(awaiting=False), _text("never seen")])

    async def run():
        return [frame async for frame in run_events.iterate_run_events(
            "r_test", 0, store=store, bus=run_events.get_run_bus(),
        )]

    types = _frame_types(asyncio.run(run()))
    assert types == ["text", "done"]
