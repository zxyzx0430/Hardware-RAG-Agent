"""Synthetic non-MCP resume against an isolated SQLite approval store.

The Agent checkpoint and writer infrastructure are controlled test doubles;
the resume route, receipt checks and approval persistence are production code.
No tool or model is executed.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import chat_routes, hitl_pause
from app.db import recovery_models  # noqa: F401
from app.db.database import Base
from app.db.run_store import RunStore, RuntimeRunStore
from src.agent import context_guard, hitl_handler, run_events
from src.agent.exceptions import ToolContext


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("receipt_present", [True, False])
async def test_resume_binds_approved_arguments(tmp_path, monkeypatch, changed, receipt_present):
    engine = create_engine(f"sqlite:///{tmp_path / 'approval.sqlite'}")
    Base.metadata.create_all(bind=engine)
    store = RuntimeRunStore(RunStore(session_factory=sessionmaker(bind=engine, expire_on_commit=False)))
    sid, run_id, call_id = "synthetic-session", "synthetic-run", "synthetic-call"
    original = {"name": "write_file", "args": {"path": "original.txt", "content": "original"}, "call_id": call_id}
    pending = {"name": "write_file", "args": {"path": "changed.txt", "content": "changed"}, "call_id": call_id} if changed else original
    store.create_run({"id": run_id, "session_id": sid, "status": run_events.RUN_STATUS_AWAITING_CONFIRMATION})
    store.create_pending_approval({"id": "pa-synthetic", "run_id": run_id, "call_id": call_id,
        "tool_name": original["name"], "args_json": json.dumps(original["args"]), "status": "pending"})
    snapshot = chat_routes.AgentRequestSnapshot(session_delete_epoch="epoch", memory_clear_epoch="memory",
        principal_id="principal", business_session_id=sid, request_id="request", pending_call_ids=(call_id,),
        pending_call_fingerprints=chat_routes._pending_call_fingerprints([original]),
        tool_context=ToolContext(session_id=sid))
    key = (sid, "request", "epoch")
    state = SimpleNamespace(config={"configurable": {"thread_id": "owner", "checkpoint_id": "cp"}},
                            next=("tools",), tasks=())
    if receipt_present:
        hitl_pause.record_pause(key, hitl_pause.make_pause_receipt(state, [original], "owner"))
    agent = SimpleNamespace(aget_state=AsyncMock(return_value=state))
    binding = SimpleNamespace(registry=SimpleNamespace(assert_scope=Mock()),
                              current_scope=Mock(return_value=SimpleNamespace(owner_key="owner")))
    monkeypatch.setattr(chat_routes, "_AGENT_PATH_AVAILABLE", True)
    monkeypatch.setattr(chat_routes, "_resolve_run_store", lambda: store)
    monkeypatch.setattr(chat_routes, "authorize_run_session", lambda *_: None)
    monkeypatch.setattr(chat_routes, "_capture_request_snapshot_epochs", lambda *_: ("epoch", "memory"))
    monkeypatch.setattr(chat_routes, "_get_pending_request_snapshot", lambda *_: snapshot)
    monkeypatch.setattr(chat_routes, "_verified_principal_id", lambda *_: "principal")
    monkeypatch.setattr(chat_routes, "_require_resume_snapshot_current", lambda *_: None)
    monkeypatch.setattr(chat_routes, "_clamp_snapshot_to_agent_plan_mode", lambda snap, *_: snap)
    monkeypatch.setattr(chat_routes, "_payload_with_request_snapshot", lambda payload, *_: payload)
    monkeypatch.setattr(chat_routes, "_resolve_bound_workspace", lambda *_: str(tmp_path))
    monkeypatch.setattr(chat_routes, "_resolve_creds", lambda *_: {"model": "synthetic"})
    monkeypatch.setattr(chat_routes, "_resolve_reasoning_effort", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_routes, "_session_context_window", lambda *_: 128)
    monkeypatch.setattr(context_guard, "resolve_context_budget", lambda *_: SimpleNamespace(effective_window=128))
    monkeypatch.setattr(chat_routes, "_build_agent_for_payload", AsyncMock(return_value=agent))
    monkeypatch.setattr(chat_routes, "build_agent_config", lambda *_: {"configurable": {}})
    monkeypatch.setattr(chat_routes, "_build_request_writer_binding", lambda *_: binding)
    monkeypatch.setattr(chat_routes, "_acquire_request_writer_lease_with_recovery", AsyncMock(return_value=object()))
    monkeypatch.setattr(chat_routes, "_release_request_writer_lease_with_recovery", AsyncMock())
    monkeypatch.setattr(hitl_handler, "_detect_tools_interrupt", AsyncMock(return_value=[pending]))
    start = Mock(side_effect=RuntimeError("synthetic stream start blocked"))
    monkeypatch.setattr(run_events, "start_run_task", start)
    request = Request({"type": "http", "method": "POST", "path": "/api/agent-sandbox/resume", "headers": [], "query_string": b""})
    req = chat_routes.ResumeRequest(payload=chat_routes.ChatRequest(messages=[chat_routes.ChatMessageSchema(role="user", content="confirm")], session_id=sid),
                                     decision="allow", call_id=call_id, run_id=run_id)
    try:
        if changed:
            try:
                with pytest.raises(HTTPException) as error:
                    await chat_routes.resume_agent(req, request, user={})
            except RuntimeError as exc:
                if str(exc) != "synthetic stream start blocked":
                    raise
                stored = store.list_pending_approvals(run_id)[0]
                assert json.loads(stored["args_json"]) == original["args"]
                assert stored["status"] == "allowed"
                pytest.fail("changed checkpoint args reached stream start; original SQLite approval was consumed")
            assert error.value.status_code == 409
            assert store.list_pending_approvals(run_id)[0]["status"] == "pending"
            start.assert_not_called()
        else:
            with pytest.raises(RuntimeError, match="synthetic stream start blocked"):
                await chat_routes.resume_agent(req, request, user={})
            start.assert_called_once()
            assert store.list_pending_approvals(run_id)[0]["status"] == "allowed"
    finally:
        hitl_pause.clear_pause(key)
        run_events.reset_runtime_state()
        engine.dispose()
