"""Check that an empty chunk result is visible through the document list."""
import asyncio
import tempfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import UploadFile

from app.api import kb_routes
from tests.test_kb_index_status_isolated import isolated_upload


def assert_visible_empty_chunk_error(response, doc_id):
    assert response.get("success") is True
    rows = response["data"]["documents"]
    matches = [row for row in rows if row.get("doc_id") == doc_id]
    assert len(matches) == 1
    row = matches[0]
    assert row.get("kb_id") == "kb-test"
    assert row.get("status") == "error"
    assert row.get("chunk_count") == 0
    assert "分块结果为空" in (row.get("error_message") or "")


@pytest.mark.asyncio
async def test_empty_chunk_error_visible_in_document_list(isolated_upload, monkeypatch, tmp_path):
    _, chunker, _ = isolated_upload
    chunker.chunks = []
    with tempfile.TemporaryDirectory(prefix="index-error-", dir=tmp_path) as scratch:
        monkeypatch.setattr(kb_routes, "UPLOAD_DIR", Path(scratch))
        response = await kb_routes.kb_upload(
            file=UploadFile(file=BytesIO(b"# Synthetic fixture\n\nNonempty text."), filename="empty-chunks.md"),
            kb_id="kb-test", chunk_method=None, chunk_size=None, small_chunk_size=None, user={"id": "test"},
        )
        assert response["success"] is True and response["data"]["status"] == "indexing"
        doc_id = response["data"]["doc_id"]
        await asyncio.gather(*tuple(kb_routes._bg_tasks))
        listing = kb_routes.kb_list(kb_id="kb-test")
        assert_visible_empty_chunk_error(listing, doc_id)

        with pytest.raises(AssertionError):
            assert_visible_empty_chunk_error(listing, "different-document")
        row = next(row for row in listing["data"]["documents"] if row["doc_id"] == doc_id)
        for key, value in (("status", "indexed"), ("error_message", "other error"), ("kb_id", "other-kb")):
            changed = {"success": True, "data": {"documents": [{**row, key: value}]}}
            with pytest.raises(AssertionError):
                assert_visible_empty_chunk_error(changed, doc_id)
