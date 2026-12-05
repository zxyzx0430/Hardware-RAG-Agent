"""Real tool dispatch and SQLite readback for approved selective forgetting."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.memory_models import MemoryEntry
from app.db.memory_store import MemoryStore
from src.agent.core.toolkit.permission_classifier import PermissionClassifier
from src.agent.core.toolkit.tool_router import ToolRouter
from src.agent.exceptions import ToolContext
from src.agent.mcp_authorization import MCPRequestAuthorizations
from src.agent.tools.groups.memory import MemoryForgetTool, MemorySearchTool


class _AuditRecords:
    def __init__(self):
        self.records = []

    def record(self, record):
        self.records.append(record)


@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_selective_forget_receipt_matches_durable_fresh_session_state(
    tmp_path, monkeypatch, decision,
):
    """A granted forget mutates only its target and leaves a truthful receipt."""
    monkeypatch.setenv("HARDWARE_AGENT_HOME", str(tmp_path / "memory-home"))
    db_url = f"sqlite:///{tmp_path / 'memory.sqlite3'}"
    writer = create_engine(db_url)
    MemoryEntry.__table__.create(writer)
    store = MemoryStore(session_factory=sessionmaker(bind=writer))
    records = _AuditRecords()
    router = ToolRouter(records)
    try:
        target = store.create(kind="preference", tier="user", content="Preferred board is Pico.")
        unrelated = store.create(kind="preference", tier="user", content="Choose metric units.")
        forget = MemoryForgetTool(store=store)
        auth = MCPRequestAuthorizations([])
        args = {"id": target["id"]}
        call_id = "forget-preferred-board"
        calls = [{"call_id": call_id, "name": forget.name, "args": args}]
        specs = {forget.name: forget}
        context = ToolContext(
            session_id="original-session", request_tools=specs, mcp_authorization=auth,
        )
        assert auth.next_confirmation(calls, specs, PermissionClassifier(), context) == calls[0]
        assert store.get(target["id"]) is not None
        assert auth.validate_confirmation(call_id, calls)
        auth.resolve_confirmation(call_id, decision)
        receipt = await router.dispatch(call_id, forget.name, args, context, tool_spec=forget)
        assert receipt["metadata"]["call_id"] == call_id
        assert receipt["success"] is (decision == "allow")
        if decision == "allow":
            assert receipt["data"]["id"] == target["id"]
            assert receipt["data"]["deleted"] is True
        else:
            assert not (receipt.get("data") or {}).get("deleted")
        record, = records.records
        assert record.decision == decision
        assert record.decision_source == f"user_{decision}"
    finally:
        writer.dispose()

    reader = create_engine(db_url)
    try:
        read_store = MemoryStore(session_factory=sessionmaker(bind=reader))
        search = MemorySearchTool(store=read_store)
        fresh = ToolContext(session_id="fresh-session")
        result = await router.dispatch(
            "search-preferred-board", search.name,
            {"query": "Pico", "tier": "user", "kind": "preference"},
            fresh, tool_spec=search,
        )
        assert result["success"] is True
        hits = result["data"]["results"]
        expected = [] if decision == "allow" else [target["id"]]
        assert [entry["id"] for entry in hits] == expected
        assert read_store.get(unrelated["id"]) == unrelated
        active_ids = {entry["id"] for entry in read_store.list(tier="user", status="active")}
        assert active_ids == {unrelated["id"], *expected}
    finally:
        reader.dispose()
