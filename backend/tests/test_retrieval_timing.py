"""Timing travels through the production retrieval and tool SSE paths."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from src.agent.core.toolkit import tool_router
from src.agent.exceptions import ToolContext
from src.agent.sse_helpers import convert_tool_message_to_sse
from src.agent.tools.groups.retrieval.search_docs import SearchDocsTool
from src.rag import kb_manager as kb_module, reranker
from src.rag.search import _SEARCH_CACHE
from src.rag.timing import new_retrieval_timing, retrieval_timing
from tests.test_rag_rank_merge import _fused_result, _manager_with_results


@pytest.mark.parametrize("mode,expected", [("ok", "completed"), ("fallback", "fallback"), ("error", "failed"), ("timeout", "timeout")])
def test_retrieval_stage_timing(monkeypatch, mode, expected):
    items = [_fused_result("kb", "a", .5, .03), _fused_result("kb", "b", .5, .02)]
    manager = _manager_with_results(monkeypatch, {"kb": items})
    manager._get_searchable_document_ids = lambda ids: {"kb": frozenset({"a", "b"})}
    manager._apply_big_chunk_lookup = lambda results: results
    def rank(query, texts):
        if mode == "error":
            raise RuntimeError("fail")
        if mode == "timeout":
            import time
            time.sleep(.05)
        return [(0, 1.0), (1, 0.5)] if mode == "ok" else [(0, 0.0), (1, 0.0)]
    monkeypatch.setattr(reranker, "rerank", rank)
    monkeypatch.setattr(kb_module, "_RERANKER_TIMEOUT_S", .001 if mode == "timeout" else 5)
    timing = new_retrieval_timing()
    token = retrieval_timing.set(timing)
    try:
        assert len(asyncio.run(manager.search_all_enabled("q"))) == 2
    finally:
        retrieval_timing.reset(token)
    assert timing["recall_status"] == "completed"
    assert timing["recall_ms"] is not None
    assert timing["rerank_status"] == expected
    assert timing["rerank_ms"] is not None
    assert timing["parent_lookup_ms"] is not None


@pytest.mark.asyncio
async def test_search_tool_cache_failure_and_sse(monkeypatch):
    _SEARCH_CACHE.clear()
    manager = _manager_with_results(monkeypatch, {"kb": [_fused_result("kb", "a", .5, .03)]})
    manager._get_searchable_document_ids = lambda ids: {"kb": frozenset({"a"})}
    manager._apply_big_chunk_lookup = lambda results: results
    manager.get_search_cache_signature = lambda ids: ("v1",)
    monkeypatch.setattr(kb_module, "get_kb_manager", lambda: manager)
    tool = SearchDocsTool()
    first = await tool.execute({"query": "timing unique"}, ToolContext())
    second = await tool.execute({"query": "timing unique"}, ToolContext())
    assert first["retrieval_timing"]["signature_checks"] == 2
    assert first["retrieval_timing"]["signature_status"] == "completed"
    assert isinstance(first["retrieval_timing"]["signature_ms"], float)
    assert first["retrieval_timing"]["recall_status"] == "completed"
    assert first["retrieval_timing"]["rerank_status"] == "skipped"
    assert second["retrieval_timing"]["cache_hit"] is True
    assert second["retrieval_timing"]["recall_ms"] is None
    assert second["retrieval_timing"]["rerank_ms"] is None
    assert second["retrieval_timing"]["cache_lookup_ms"] is not None
    assert second["retrieval_timing"]["by_kb"] == {}
    state = tool_router._DispatchState(call_id="1", spec=SimpleNamespace(name="search_docs"), args={}, ctx=ToolContext(), start_ms=0)
    envelope = tool_router._success_envelope(state, first).model_dump()
    # A large result exercises the actual ToolMessage -> SSE converter.
    envelope["output"] = "large" * 20000
    msg = ToolMessage(content=json.dumps(envelope), tool_call_id="1", name="search_docs")
    events = convert_tool_message_to_sse(msg, {})
    payload = next(json.loads(line[6:]) for line in events.splitlines() if line.startswith("data: ") and '"retrieval_timing"' in line and '"tool": "search_docs"' in line)
    assert payload["retrieval_timing"] == first["retrieval_timing"]
    manager.get_search_cache_signature = lambda ids: None
    failed = await tool.execute({"query": "failure"}, ToolContext())
    assert failed["retrieval_timing"]["status"] == "failed"
    assert failed["retrieval_timing"]["cache_hit"] is None
    assert failed["retrieval_timing"]["signature_status"] == "failed"
    assert failed["retrieval_timing"]["signature_checks"] == 1
    assert failed["retrieval_timing"]["total_ms"] is not None
    _SEARCH_CACHE.clear()



@pytest.mark.asyncio
async def test_failed_recall_records_time(monkeypatch):
    _SEARCH_CACHE.clear()
    manager = _manager_with_results(monkeypatch, {"kb": []})
    manager.get_search_cache_signature = lambda ids: ("v1",)
    def fail(ids):
        raise RuntimeError("scope lookup failed")
    manager._get_searchable_document_ids = fail
    monkeypatch.setattr(kb_module, "get_kb_manager", lambda: manager)
    result = await SearchDocsTool().execute({"query": "failed recall"}, ToolContext())
    timing = result["retrieval_timing"]
    assert timing["cache_hit"] is False
    assert timing["status"] == "failed"
    assert timing["recall_status"] == "failed"
    assert timing["recall_ms"] is not None
    assert timing["rerank_ms"] is None
    _SEARCH_CACHE.clear()


@pytest.mark.parametrize("fail_vector", [False, True])
def test_real_per_kb_stages_capture_success_and_failure(monkeypatch, fail_vector):
    from src.rag.vector_store import SearchResult
    from src.rag.kb_manager import KnowledgeBaseManager
    item = SearchResult(content="data", metadata={"doc_id": "a"}, score=.9, doc_id="a")
    manager = _manager_with_results(monkeypatch, {"kb": []})
    manager.search = KnowledgeBaseManager.search.__get__(manager)
    manager.get_kb = lambda kb_id: SimpleNamespace(id=kb_id, name=kb_id, enabled=True)
    manager._get_searchable_document_ids = lambda ids: {"kb": frozenset({"a"})}
    manager._apply_big_chunk_lookup = lambda results: results
    def vector(*args, **kwargs):
        if fail_vector:
            raise ValueError("vector failure")
        return [item]
    manager._get_store = lambda kb: SimpleNamespace(search=vector)
    manager._bm25_search = lambda *args: [item]
    timing = new_retrieval_timing()
    token = retrieval_timing.set(timing)
    try:
        asyncio.run(manager.search_all_enabled("q"))
    finally:
        retrieval_timing.reset(token)
    row = timing["by_kb"]["kb"]
    assert row["store_setup_status"] == "completed"
    assert row["store_setup_ms"] is not None
    assert row["vector_status"] == ("failed" if fail_vector else "completed")
    assert isinstance(row["vector_ms"], float)
    assert row["status"] == ("failed" if fail_vector else "completed")
    assert row["bm25_status"] == ("skipped" if fail_vector else "completed")
    assert row["rrf_status"] == ("skipped" if fail_vector else "completed")
    if fail_vector:
        assert timing["recall_status"] == "failed"
    else:
        assert isinstance(row["bm25_ms"], float) and isinstance(row["rrf_ms"], float)
