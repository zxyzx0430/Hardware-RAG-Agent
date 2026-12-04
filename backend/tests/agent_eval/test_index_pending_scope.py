"""Verify an indexing document is excluded from real vector search scope."""
import asyncio
import copy
import tempfile
import uuid
from io import BytesIO
from pathlib import Path

import chromadb
import pytest
from fastapi import UploadFile
from langchain_chroma import Chroma

from app.api import kb_routes
from app.db.models import KnowledgeDoc
from src.rag.kb_manager import KnowledgeBaseManager
from src.rag.vector_store import HardwareVectorStore
from tests.agent_eval.test_index_vector_acceptance import SyntheticEmbeddings
from tests.test_kb_index_status_isolated import isolated_upload


@pytest.mark.asyncio
async def test_indexing_document_excluded_from_search(isolated_upload, monkeypatch, tmp_path):
    _, chunker, sessions = isolated_upload
    from src.rag import vector_store
    monkeypatch.setattr(vector_store.settings, "embedding_api_key", "")
    monkeypatch.setattr(vector_store.settings, "embedding_base_url", "")
    scratch = tempfile.TemporaryDirectory(prefix="index-pending-", dir=tmp_path)
    root = Path(scratch.name)
    monkeypatch.setattr(kb_routes, "UPLOAD_DIR", root)
    name = "eval-pending-" + uuid.uuid4().hex
    store = HardwareVectorStore(collection_name=name, persist_dir=root / "unused")
    embeddings = SyntheticEmbeddings()
    store.embeddings = embeddings
    client = chromadb.EphemeralClient()
    store._db = Chroma(client=client, collection_name=name, embedding_function=embeddings,
                       collection_metadata={"hnsw:space": "cosine"})
    manager = KnowledgeBaseManager(db_session_factory=sessions)
    monkeypatch.setattr(manager, "_get_store", lambda _kb: store)
    monkeypatch.setattr(manager, "_rebuild_bm25", lambda _kb_id: None)
    monkeypatch.setattr(manager, "_bm25_search", lambda *_args: [])
    monkeypatch.setattr(kb_routes, "_get_kb_manager", lambda: manager)
    entered, release = asyncio.Event(), asyncio.Event()
    worker = kb_routes._run_index_worker
    async def gated_worker(func, *args):
        if func is kb_routes._parse_file:
            entered.set()
            await release.wait()
        return await worker(func, *args)
    monkeypatch.setattr(kb_routes, "_run_index_worker", gated_worker)
    tasks = set()
    try:
        existing_tasks = set(kb_routes._bg_tasks)
        response = await kb_routes.kb_upload(
            file=UploadFile(file=BytesIO(b"# Synthetic fixture\n\nSTM32 GPIO modes are defined by MODER."), filename="pending.md"),
            kb_id="kb-test", chunk_method=None, chunk_size=None, small_chunk_size=None, user={"id": "test"},
        )
        tasks = set(kb_routes._bg_tasks) - existing_tasks
        assert response["success"] is True and response["data"]["status"] == "indexing"
        assert len(tasks) == 1
        doc_id = response["data"]["doc_id"]
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert not release.is_set() and all(not task.done() for task in tasks)
        with sessions() as db:
            doc = db.query(KnowledgeDoc).filter_by(doc_id=doc_id).one()
            assert (doc.status, doc.chunk_count) == ("indexing", 0)
        text = "STM32 GPIO modes are defined by MODER."
        with sessions() as db:
            db.add(KnowledgeDoc(doc_id="indexed-control", kb_id="kb-test", title="control.md",
                                status="indexed", chunk_count=1, error_message=""))
            db.commit()
        assert manager.ingest_chunks("kb-test", copy.deepcopy(chunker.chunks), "indexed-control") > 0
        assert manager.ingest_chunks("kb-test", chunker.chunks, doc_id) > 0
        assert {hit.doc_id for hit in store.search(text, k=5)} == {"indexed-control", doc_id}
        assert {hit.doc_id for hit in manager.search("kb-test", text, k=5)} == {"indexed-control"}
        release.set()
        await asyncio.gather(*tasks)
        with sessions() as db:
            doc = db.query(KnowledgeDoc).filter_by(doc_id=doc_id).one()
            assert doc.status == "indexed" and doc.chunk_count > 0 and doc.error_message == ""
        assert any(hit.doc_id == doc_id and text in hit.content for hit in manager.search("kb-test", text, k=5))
    finally:
        release.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            client.delete_collection(name)
        finally:
            scratch.cleanup()
