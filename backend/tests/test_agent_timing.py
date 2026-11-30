"""Privacy-safe timing coverage for the Agent's streamed execution path."""

import json
import logging
import uuid
from collections import Counter

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from src.agent import hitl_handler, sse_adapter
from tests.stream_writer_lease_support import authenticated_test_stream


def _event_payloads(events: list[str]) -> list[dict]:
    payloads = []
    for event in events:
        for line in event.splitlines():
            if line.startswith("data: "):
                payloads.append(json.loads(line[6:]))
    return payloads


def _timing_records(caplog) -> list[dict]:
    records = []
    for record in caplog.records:
        message = record.getMessage()
        prefix = "agent_timing "
        if message.startswith(prefix):
            records.append(json.loads(message[len(prefix):]))
    return records


class _ModelOutputAgent:
    async def astream(self, _events, *, config, stream_mode, **_kwargs):
        assert stream_mode == ["messages", "updates"]
        callbacks = config.get("callbacks", [])
        handlers = callbacks if isinstance(callbacks, (list, tuple)) else callbacks.handlers
        run_id = uuid.UUID(int=1)
        for handler in handlers:
            handler.on_chat_model_start({}, [], run_id=run_id)
            handler.on_llm_new_token("PRIVATE_MODEL_TOKEN", run_id=run_id)
            handler.on_llm_end(None, run_id=run_id)
        yield "messages", (AIMessageChunk(content="PRIVATE_ANSWER_MARKER"), {})
        yield "updates", {
            "model": {"messages": [AIMessage(content="PRIVATE_ANSWER_MARKER")]},
        }


class _FailingAgent:
    async def astream(self, _events, *, config, stream_mode, **_kwargs):
        if False:
            yield None
        callbacks = config.get("callbacks", [])
        handlers = callbacks if isinstance(callbacks, (list, tuple)) else callbacks.handlers
        run_id = uuid.UUID(int=2)
        for handler in handlers:
            handler.on_chat_model_start({}, [], run_id=run_id)
            handler.on_llm_new_token("PRIVATE_PARTIAL_MARKER", run_id=run_id)
            handler.on_llm_error(RuntimeError("PRIVATE_ERROR_MARKER"), run_id=run_id)
        raise RuntimeError("PRIVATE_ERROR_MARKER")


async def _no_resume(*_args, **_kwargs):
    if False:
        yield ""


@pytest.mark.asyncio
async def test_agent_stream_emits_model_timing_without_payload(
    monkeypatch, caplog,
):
    monkeypatch.setattr(
        sse_adapter,
        "init_stream_state",
        lambda *_args: {"step_index": 0, "text_buffer": "", "pending_tool_calls": set()},
    )
    monkeypatch.setattr(hitl_handler, "handle_auto_resume", _no_resume)
    stream_double = _ModelOutputAgent()
    with authenticated_test_stream(
        monkeypatch, stream_double, business_session_id="private-session-marker",
    ) as (agent, config, _queue_id):
        with caplog.at_level(logging.INFO, logger="src.agent.telemetry"):
            events = [
                event async for event in sse_adapter.stream_agent_to_sse(
                    agent,
                    {"messages": []},
                    config,
                    Counter(),
                    model="test-model",
                )
            ]

    records = _timing_records(caplog)
    by_event = {record["event"]: record for record in records}
    assert {"request_start", "model_call_start", "model_first_output", "model_call_end", "request_end"} <= set(by_event)
    request_id = by_event["request_start"]["request_id"]
    assert all(record["request_id"] == request_id for record in records)
    assert by_event["model_call_end"]["duration_ms"] >= 0
    assert by_event["model_call_end"]["first_output_ms"] >= 0
    assert by_event["request_end"]["outcome"] == "completed"
    payloads = _event_payloads(events)
    assert [payload["type"] for payload in payloads] == ["model_timing", "text", "model_timing"]
    timing = payloads[-1]
    assert timing["clock"] == "server_perf_counter"
    assert timing["callback_configured"] is True
    assert len(timing["calls"]) == 1
    assert timing["calls"][0]["status"] == "complete"
    assert timing["calls"][0]["duration_ms"] >= 0
    assert "PRIVATE_MODEL_TOKEN" not in json.dumps(timing)
    assert "PRIVATE_ANSWER_MARKER" not in json.dumps(timing)
    assert "agent_timing" not in "\n".join(events)
    assert "PRIVATE_MODEL_TOKEN" not in caplog.text
    assert "PRIVATE_ANSWER_MARKER" not in caplog.text
    assert "private-session-marker" not in caplog.text


@pytest.mark.asyncio
async def test_agent_stream_records_safe_error_and_closes_model_call(monkeypatch, caplog):
    monkeypatch.setattr(
        sse_adapter,
        "init_stream_state",
        lambda *_args: {"step_index": 0, "text_buffer": "", "pending_tool_calls": set()},
    )
    monkeypatch.setattr(hitl_handler, "handle_auto_resume", _no_resume)

    stream_double = _FailingAgent()
    with authenticated_test_stream(
        monkeypatch, stream_double, business_session_id="timing-error-test",
    ) as (agent, config, _queue_id):
        with caplog.at_level(logging.INFO, logger="src.agent.telemetry"):
            with pytest.raises(RuntimeError, match="PRIVATE_ERROR_MARKER"):
                async for _ in sse_adapter.stream_agent_to_sse(
                    agent, {"messages": []}, config, Counter(), model="test-model",
                ):
                    pass

    by_event = {record["event"]: record for record in _timing_records(caplog)}
    assert by_event["model_call_end"]["status"] == "error"
    assert by_event["model_call_end"]["first_output_observed"] is True
    assert by_event["request_end"]["outcome"] == "error"
    assert by_event["request_end"]["error_type"] == "RuntimeError"
    assert "PRIVATE_PARTIAL_MARKER" not in caplog.text
    assert "PRIVATE_ERROR_MARKER" not in caplog.text


def test_model_timing_snapshot_preserves_incomplete_and_error_without_content():
    from src.agent.telemetry import AgentRequestTiming, AgentTimingCallback
    timing = AgentRequestTiming()
    callback = AgentTimingCallback(timing)
    callback.on_chat_model_start({}, [["PRIVATE_PROMPT"]], run_id="one")
    snapshot = timing.model_timing_snapshot()
    assert snapshot["calls"][0]["status"] == "incomplete"
    assert snapshot["calls"][0]["duration_ms"] is None
    callback.on_llm_error(RuntimeError("PRIVATE_ERROR"), run_id="one")
    snapshot = timing.model_timing_snapshot()
    assert snapshot["calls"][0]["status"] == "error"
    assert snapshot["calls"][0]["duration_ms"] >= 0
    assert "PRIVATE" not in json.dumps(snapshot)
