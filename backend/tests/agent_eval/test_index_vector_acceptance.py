"""Isolated upload acceptance using real Chroma and synthetic embeddings."""
import asyncio
import tempfile
import uuid
from io import BytesIO
from pathlib import Path

import chromadb
import pytest
from fastapi import UploadFile
from langchain_chroma import Chroma
from langchain_core.embeddings import Embeddings

from app.api import kb_routes
from app.db.models import KnowledgeDoc
from src.rag.kb_manager import KnowledgeBaseManager
from src.rag.vector_store import HardwareVectorStore
from tests.test_kb_index_status_isolated import isolated_upload


class SyntheticEmbeddings(Embeddings):
    def embed_documents(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, _text):
        return [1.0, 0.0, 0.0]


def assert_vector_evidence(store, doc_id, kb_id, text):
    """Read stored vectors and independently retrieve the same document."""
    rows = store.db.get(where={"doc_id": doc_id}, include=["documents", "metadatas", "embeddings"])
    assert len(rows["ids"]) > 0
    assert len(rows["embeddings"]) == len(rows["ids"])
    assert all(len(vector) > 0 for vector in rows["embeddings"])
    assert any(text in body and meta.get("doc_id") == doc_id and meta.get("kb_id") == kb_id
               for body, meta in zip(rows["documents"], rows["metadatas"]))
    hits = store.search(text, k=1)
    assert any(hit.doc_id == doc_id and hit.metadata.get("kb_id") == kb_id and text in hit.content
               for hit in hits)


@pytest.mark.asyncio
async def test_indexed_document_has_real_retrievable_vectors(isolated_upload, monkeypatch, tmp_path):
    _, _, sessions = isolated_upload
    from src.rag import vector_store
    monkeypatch.setattr(vector_store.settings, "embedding_api_key", "")
    monkeypatch.setattr(vector_store.settings, "embedding_base_url", "")
    scratch = tempfile.TemporaryDirectory(prefix="index-vector-", dir=tmp_path)
    root = Path(scratch.name)
    monkeypatch.setattr(kb_routes, "UPLOAD_DIR", root)
    name = "eval-index-" + uuid.uuid4().hex
    store = HardwareVectorStore(collection_name=name, persist_dir=root / "unused")
    embeddings = SyntheticEmbeddings()
    store.embeddings = embeddings
    client = chromadb.EphemeralClient()
    store._db = Chroma(client=client, collection_name=name,
                       embedding_function=embeddings, collection_metadata={"hnsw:space": "cosine"})
    manager = KnowledgeBaseManager(db_session_factory=sessions)
    monkeypatch.setattr(manager, "_get_store", lambda _kb: store)
    # BM25 is not needed for this vector-only acceptance and must not write user state.
    monkeypatch.setattr(manager, "_rebuild_bm25", lambda _kb_id: None)
    monkeypatch.setattr(kb_routes, "_get_kb_manager", lambda: manager)
    try:
        response = await kb_routes.kb_upload(
            file=UploadFile(file=BytesIO(b"# Synthetic document\n\nSTM32 GPIO modes are defined by MODER."), filename="fixture.md"),
            kb_id="kb-test", chunk_method=None, chunk_size=None, small_chunk_size=None, user={"id": "test"},
        )
        assert response["success"] is True and response["data"]["status"] == "indexing"
        doc_id = response["data"]["doc_id"]
        await asyncio.gather(*tuple(kb_routes._bg_tasks))
        with sessions() as db:
            doc = db.query(KnowledgeDoc).filter_by(doc_id=doc_id).one()
            assert doc.status == "indexed" and doc.chunk_count > 0 and doc.error_message == ""
        text = "STM32 GPIO modes are defined by MODER."
        assert_vector_evidence(store, doc_id, "kb-test", text)
        # A different document identity or fabricated body cannot satisfy the oracle.
        with pytest.raises(AssertionError):
            assert_vector_evidence(store, "not-the-uploaded-document", "kb-test", text)
        with pytest.raises(AssertionError):
            assert_vector_evidence(store, doc_id, "kb-test", "fabricated body")
        store.db.delete(ids=store.db.get(where={"doc_id": doc_id})["ids"])
        with pytest.raises(AssertionError):
            assert_vector_evidence(store, doc_id, "kb-test", text)
    finally:
        try:
            client.delete_collection(name)
        finally:
            scratch.cleanup()
