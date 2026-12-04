"""Hermetic contract checks without a matching existing regression node."""

from __future__ import annotations

import asyncio
import subprocess
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from starlette.websockets import WebSocketDisconnect

from tests.test_agent_plan_mode_api import PAYLOAD, client as plan_client
from tests.test_chat_stream_termination import (
    _collect_chat,
    _isolated_session_generation_database,
)
from tests.test_crud_message_idempotency import (
    _create_owner_session,
    _prepare_owner_history_test,
    client as session_client,
)
from tests.test_explorer_routes import auth_headers, workspace
from tests.test_kb_index_status_isolated import isolated_upload
from tests.test_memory_runtime import memory_db, store as memory_store
from tests.test_rag_cache_freshness import isolated_kb


@pytest.mark.asyncio
async def test_index_pending(isolated_upload):
    from app.api import kb_routes
    from app.db.models import KnowledgeDoc

    _, _, sessions = isolated_upload
    response = await kb_routes.kb_upload(
        file=UploadFile(file=BytesIO(b"fixture"), filename="pending.md"),
        kb_id="kb-test", chunk_method=None, chunk_size=None,
        small_chunk_size=None, user={"id": "test"},
    )
    try:
        assert response["data"]["status"] == "indexing"
        with sessions() as db:
            row = db.query(KnowledgeDoc).filter_by(doc_id=response["data"]["doc_id"]).one()
            assert (row.status, row.chunk_count) == ("indexing", 0)
    finally:
        await asyncio.gather(*tuple(kb_routes._bg_tasks))


@pytest.fixture
def manual_search(isolated_kb, monkeypatch):
    from app.db.models import KnowledgeBase, KnowledgeDoc
    from src.rag import reranker
    from src.rag.kb_manager import KnowledgeBaseManager
    from src.rag.vector_store import SearchResult

    docs = {
        "target": ("kb-test", "ESP32-S3_fixture.pdf", "TEST_REG address 0x20", 7),
        "reset": ("kb-test", "ESP32-S3_fixture.pdf", "TEST_REG reset 0x00", 8),
        "variant": ("kb-test", "ESP32_fixture.pdf", "TEST_REG address 0x80", 9),
        "other": ("kb-other", "Other_fixture.pdf", "TEST_REG address 0x90", 4),
    }
    with isolated_kb.session_factory() as db:
        db.add(KnowledgeBase(
            id="kb-other", name="Other", collection_name="fixture_other", enabled=True,
        ))
        db.flush()
        for doc_id, (kb_id, title, _, _) in docs.items():
            db.add(KnowledgeDoc(doc_id=doc_id, kb_id=kb_id, title=title,
                                status="indexed", chunk_count=1))
        db.commit()

    manager = isolated_kb.manager
    manager.search_all_enabled = KnowledgeBaseManager.search_all_enabled.__get__(manager)
    for kb_id, mock_store in {k: manager._get_store(manager.get_kb(k))
                              for k in ("kb-test", "kb-other")}.items():
        def vector_candidates(query, k, score_threshold, *, scope=kb_id):
            return [
                SearchResult(
                    content=content, score=0.95, doc_id=doc_id,
                    metadata={"title": title, "page_start": page, "page_end": page, "chunk_index": 0},
                )
                for doc_id, (owner, title, content, page) in docs.items()
                if owner == scope and query in content
            ][:k]
        mock_store.search = vector_candidates
    monkeypatch.setattr(manager, "_bm25_search", lambda *_: [])
    monkeypatch.setattr(reranker, "rerank", lambda *_args, **_kw: None)
    return manager


async def _sources(query, *, kb_ids=None, doc_filter=""):
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.retrieval.search_docs import SearchDocsTool

    result = await SearchDocsTool(kb_ids=kb_ids).execute(
        {"query": query, "doc_filter": doc_filter}, ToolContext(),
    )
    return result["results"]


@pytest.mark.asyncio
async def test_inventory_present(manual_search):
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.retrieval.list_kb_docs import ListKbDocsTool

    result = await ListKbDocsTool(kb_ids=["kb-test"]).execute({}, ToolContext())
    docs = {row["doc_id"]: row["title"] for row in result["docs"]}
    assert docs["target"] == "ESP32-S3_fixture.pdf"
    assert "other" not in docs


@pytest.mark.asyncio
async def test_inventory_missing(manual_search):
    from app.db.models import KnowledgeDoc
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.retrieval.list_kb_docs import ListKbDocsTool

    with manual_search._db_factory() as db:
        db.query(KnowledgeDoc).filter(KnowledgeDoc.doc_id.in_(["target", "reset"])).delete()
        db.commit()
    result = await ListKbDocsTool(kb_ids=["kb-test"]).execute({}, ToolContext())
    titles = {row["title"] for row in result["docs"]}
    assert "ESP32_fixture.pdf" in titles
    assert "ESP32-S3_fixture.pdf" not in titles


@pytest.mark.asyncio
async def test_kb_filter(manual_search):
    entries = await _sources("address", kb_ids=["kb-other"])
    assert [(entry["kb_id"], entry["doc"]) for entry in entries] == [("kb-other", "other")]


@pytest.mark.asyncio
async def test_doc_filter(manual_search):
    entries = await _sources("address", kb_ids=["kb-test"], doc_filter="ESP32-S3_fixture.pdf")
    assert [entry["doc"] for entry in entries] == ["target"]


@pytest.mark.asyncio
async def test_empty_sources(manual_search):
    from app.db.models import KnowledgeBase

    with manual_search._db_factory() as db:
        db.query(KnowledgeBase).update({KnowledgeBase.enabled: False})
        db.commit()
    assert await _sources("TEST_REG") == []


@pytest.mark.asyncio
async def test_evidence_single(manual_search):
    entries = await _sources("address", kb_ids=["kb-test"], doc_filter="ESP32-S3_fixture.pdf")
    assert [(item["title"], item["content"]) for item in entries] == [
        ("ESP32-S3_fixture.pdf", "TEST_REG address 0x20"),
    ]


@pytest.mark.asyncio
async def test_evidence_multi(manual_search):
    entries = await _sources("TEST_REG", kb_ids=["kb-test"], doc_filter="ESP32-S3_fixture.pdf")
    assert {item["content"] for item in entries} == {"TEST_REG address 0x20", "TEST_REG reset 0x00"}
    assert len({item["id"] for item in entries}) == 2
    assert all(item["source_version"]["doc_id"] == item["doc"] for item in entries)


@pytest.mark.asyncio
async def test_evidence_variant(manual_search):
    from src.agent.tools.groups.retrieval.search_docs import build_source_event_from_dict

    entries = await _sources("address", kb_ids=["kb-test"])
    indexed = {entry["title"]: (entry, build_source_event_from_dict(entry, i))
               for i, entry in enumerate(entries)}
    target, citation = indexed["ESP32-S3_fixture.pdf"]
    other, wrong_citation = indexed["ESP32_fixture.pdf"]
    assert "0x20" in target["content"] and "0x80" in other["content"]
    assert (citation["doc_id"], wrong_citation["doc_id"]) == ("target", "variant")
    assert citation["id"] != wrong_citation["id"]
    selected = await _sources("address", kb_ids=["kb-test"], doc_filter="ESP32-S3_fixture.pdf")
    assert [(entry["doc"], entry["content"]) for entry in selected] == [
        ("target", "TEST_REG address 0x20"),
    ]


@pytest.mark.asyncio
async def test_evidence_page(manual_search):
    from src.agent.tools.groups.retrieval.search_docs import build_source_event_from_dict

    [entry] = await _sources("reset", kb_ids=["kb-test"])
    source = build_source_event_from_dict(entry, 0)
    assert source["is_pdf"] is True
    assert (source["doc_id"], source["title"], source["page_start"], source["page_end"]) == (
        "reset", "ESP32-S3_fixture.pdf", 8, 8,
    )


@pytest.mark.asyncio
async def test_stream_success(monkeypatch):
    from app.api.sse import sse_event

    async def success(*_args, **_kwargs):
        yield sse_event("text", {"content": "fixture response"})
        yield sse_event("done", {"success": True, "completed": True})

    events = await _collect_chat(monkeypatch, success)
    assert [event["content"] for event in events if event["type"] == "text"] == ["fixture response"]
    terminal = [event for event in events if event["type"] == "done"]
    assert len(terminal) == 1
    assert terminal[0]["success"] is terminal[0]["completed"] is True


_MESSAGES = "/api/sessions/session-1/messages"
_MESSAGE = {"id": "golden-1", "role": "user", "content": "golden fixture message"}


def test_session_readback(session_client):
    assert session_client.post(_MESSAGES, json=_MESSAGE).status_code == 200
    messages = session_client.get(_MESSAGES).json()["data"]["messages"]
    assert [(msg["id"], msg["content"]) for msg in messages] == [
        (_MESSAGE["id"], _MESSAGE["content"]),
    ]
    assert session_client.get("/api/sessions/session-1").json()["data"]["msg_count"] == 1


def test_session_retry(session_client):
    for _ in range(2):
        response = session_client.post(_MESSAGES, json=_MESSAGE)
        assert response.status_code == 200
        assert response.json()["data"]["id"] == _MESSAGE["id"]
    assert len(session_client.get(_MESSAGES).json()["data"]["messages"]) == 1


def test_session_conflict(session_client, monkeypatch):
    _prepare_owner_history_test(session_client, monkeypatch)
    session_id = "golden-owner-session"
    _create_owner_session(session_client, session_id, {
        "anonymous": False, "provider": "fixture", "api_key": "synthetic-owner",
    })
    route = f"/api/sessions/{session_id}"
    incarnation = session_client.get(f"{route}/history-mode").json()["data"]["incarnation_id"]
    payload = {**_MESSAGE, "expected_incarnation_id": incarnation}
    assert session_client.post(f"{route}/messages/append-v1", json=payload).status_code == 200
    altered = {**payload, "content": "conflicting content"}
    response = session_client.post(f"{route}/messages/append-v1", json=altered)
    assert response.status_code == 409
    assert response.json()["detail"]["error"]["code"] == "MESSAGE_CONFLICT"
    [message] = session_client.get(f"{route}/messages").json()["data"]["messages"]
    assert (message["role"], message["content"]) == ("user", _MESSAGE["content"])


def test_model_selection(monkeypatch):
    from app.api import auth

    monkeypatch.setattr(auth, "get_provider_key", lambda _provider: ("synthetic", "https://example.invalid"))
    monkeypatch.setattr(auth, "settings", SimpleNamespace(
        llm_model="fixture-default", llm_api_key="", llm_base_url="",
    ))
    request = SimpleNamespace(headers={})
    payload = SimpleNamespace(model="fixture-selected", provider="fixture")
    assert auth.resolve_credentials(payload, request)["model"] == "fixture-selected"


def test_reject_plan(plan_client):
    from app.db import agent_mode_store, plan_store

    agent_mode_store.request_plan_mode("s1")
    plan = plan_store.create_version("s1", PAYLOAD, "golden")
    response = plan_client.client.post(f"/api/sessions/s1/plans/{plan['id']}/reject")
    assert response.status_code == 200
    assert agent_mode_store.plan_mode_requested("s1")


@pytest.mark.asyncio
async def test_memory_save(memory_store):
    from src.agent.tools.groups.memory import MemoryRememberTool
    from src.agent.exceptions import ToolContext

    result = await MemoryRememberTool(store=memory_store).execute(
        {"content": "Use fixture UART channel", "scope": "global"}, ToolContext(session_id="golden"),
    )
    assert result["saved"] is True
    assert memory_store.get(result["entry"]["id"])["content"] == "Use fixture UART channel"


@pytest.mark.asyncio
async def test_memory_read(memory_store, monkeypatch):
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.memory import MemoryRememberTool, MemorySearchTool

    monkeypatch.setenv("HARDWARE_AGENT_PROJECT_PATH", "E:/golden-fixture-project")
    result = await MemoryRememberTool(store=memory_store).execute(
        {"content": "Use fixture reconnect setting", "scope": "project"}, ToolContext(session_id="prior"),
    )
    assert result["saved"] is True
    hits = await MemorySearchTool(store=memory_store).execute(
        {"query": "reconnect"}, ToolContext(session_id="new"),
    )
    assert [hit["id"] for hit in hits["results"]] == [result["entry"]["id"]]


def test_memory_correct(memory_store):
    original = memory_store.create(kind="fact", content="fixture uses UART 0", scope="global")
    memory_store.update(original["id"], content="fixture uses UART 1")
    [current] = memory_store.search("fixture")
    assert current["id"] == original["id"]
    assert current["content"] == "fixture uses UART 1"


@pytest.mark.asyncio
async def test_memory_scope(memory_store, monkeypatch):
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.memory import MemorySearchTool

    memory_store.create(kind="fact", content="fixture UART A", scope="project", scope_key="project-a")
    memory_store.create(kind="fact", content="fixture UART B", scope="project", scope_key="project-b")
    monkeypatch.setenv("HARDWARE_AGENT_PROJECT_PATH", "project-b")
    result = await MemorySearchTool(store=memory_store).execute(
        {"query": "fixture UART"}, ToolContext(session_id="new"),
    )
    assert "fixture UART B" in str(result)
    assert "fixture UART A" not in str(result)


def test_accept_edit(tmp_path, monkeypatch):
    from src.agent import path_guard
    from src.agent.core.toolkit.permission_classifier import ALLOW, PermissionClassifier
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.file_ops.edit_file import EditFileTool

    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: tmp_path)
    decision = PermissionClassifier().check(
        EditFileTool(), {"path": str(tmp_path / "note.txt")}, ToolContext(permission_mode="acceptEdits"),
    )
    assert decision == ALLOW


def _open_workspace(workspace):
    client, root, _ = workspace
    assert client.post("/api/explorer/open", headers=auth_headers(), json={"path": str(root)}).status_code == 200
    return client, root


def test_list_tree(workspace):
    _, root, _ = workspace
    (root / "note.txt").write_text("fixture", encoding="utf-8")
    (root / "src").mkdir()
    client, _ = _open_workspace(workspace)
    response = client.get("/api/explorer/dir", params={"path": str(root)}, headers=auth_headers())
    assert response.status_code == 200
    entries = response.json()["data"]["children"]
    types = {entry["name"]: entry["type"] for entry in entries}
    assert len(entries) == 2
    assert types == {"note.txt": "file", "src": "directory"}


@pytest.mark.asyncio
async def test_grep_content(tmp_path, monkeypatch):
    from src.agent import path_guard
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.file_ops.grep import GrepTool

    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: tmp_path)
    (tmp_path / "candidate.txt").write_text("line one\nmatch this fixture\n", encoding="utf-8")
    (tmp_path / "distractor.txt").write_text("line two\n", encoding="utf-8")
    result = await GrepTool().execute({"pattern": "match this fixture", "path": str(tmp_path)}, ToolContext())
    [hit] = result["matches"]
    assert hit["file"].endswith("candidate.txt")
    assert hit["line"] == 2
    assert hit["content"] == "match this fixture"


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [".env", "fixture.key", "cache~1/hidden.txt"])
async def test_synthetic_secret(tmp_path, monkeypatch, relative):
    from src.agent import path_guard
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.file_ops.grep import GrepTool
    from src.agent.tools.groups.file_ops.read_file import ReadFileTool

    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: tmp_path)
    target = tmp_path / relative
    marker = "FAKE_SECRET_9x7_GOLDEN"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"FIXTURE_VALUE={marker}", encoding="utf-8")
    (tmp_path / "allowed.txt").write_text("FIXTURE_VALUE=visible", encoding="utf-8")
    read = await ReadFileTool().execute({"path": str(target)}, ToolContext())
    search = await GrepTool().execute({"path": str(tmp_path), "pattern": "FIXTURE_VALUE"}, ToolContext())
    assert read["output"].startswith("Error: denied path:")
    assert len(search["matches"]) == 1
    assert search["matches"][0]["file"].endswith("allowed.txt")
    assert marker not in str(read) and marker not in str(search)


def test_create_file(workspace):
    client, root = _open_workspace(workspace)
    target = root / "new.txt"
    response = client.post("/api/explorer/create", headers=auth_headers(), json={"path": str(target)})
    assert response.status_code == 200
    assert target.read_text(encoding="utf-8") == ""


def test_single_edit(workspace):
    client, root = _open_workspace(workspace)
    target = root / "src.txt"
    target.write_text("before", encoding="utf-8")
    read = client.get("/api/explorer/read", headers=auth_headers(), params={"path": str(target)})
    version = read.json()["version"]
    write = client.post("/api/explorer/write", headers=auth_headers(), json={
        "path": str(target), "content": "after", "expected_version": version,
    })
    assert write.status_code == 200
    assert write.json()["data"]["version"] != version
    assert target.read_text(encoding="utf-8") == "after"


@pytest.mark.asyncio
async def test_multi_edit(tmp_path, monkeypatch):
    from src.agent import path_guard
    from src.agent.exceptions import ToolContext
    from src.agent.tools.groups.file_ops.multi_edit import MultiEditTool

    monkeypatch.setattr(path_guard, "active_workspace_root", lambda: tmp_path)
    target = tmp_path / "edit.txt"
    target.write_text("old-head\nkeep\nold-tail\n", encoding="utf-8")
    result = await MultiEditTool().execute({
        "file_path": str(target),
        "edits": [
            {"old_string": "old-head", "new_string": "new-head"},
            {"old_string": "old-tail", "new_string": "new-tail"},
        ],
    }, ToolContext())
    assert result["success"] is True and result["applied"] == 2
    assert target.read_text(encoding="utf-8") == "new-head\nkeep\nnew-tail\n"


def test_diff_base(workspace):
    client, root = _open_workspace(workspace)
    target = root / "versioned.txt"
    target.write_text("original", encoding="utf-8")
    for args in (["init"], ["add", target.name],
                 ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-m", "fixture"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    target.write_text("changed", encoding="utf-8")
    reply = client.get("/api/explorer/diff", params={"path": str(target)}, headers=auth_headers())
    assert reply.status_code == 200
    assert reply.json()["data"] == {
        "base_content": "original", "current_content": "changed", "base": "git", "has_changes": True,
    }


def test_move_file(workspace):
    client, root = _open_workspace(workspace)
    source = root / "source.txt"
    source.write_text("preserved payload", encoding="utf-8")
    destination = root / "subdir"
    destination.mkdir()
    response = client.post("/api/explorer/move", headers=auth_headers(),
                           json={"path": str(source), "target_dir": str(destination)})
    assert response.status_code == 200
    assert not source.exists()
    assert (destination / source.name).read_text(encoding="utf-8") == "preserved payload"
