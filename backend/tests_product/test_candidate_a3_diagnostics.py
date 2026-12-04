import asyncio
import logging

from fastapi import FastAPI, HTTPException
import httpx

from app.conflict_diagnostics import (
    EvaluationConflictDiagnosticsMiddleware,
    _MAX_BODY_BYTES,
    enabled_for_evaluation,
)
from src.agent.prompts import build_system_prompt


def _request(app, method, url, *, host="127.0.0.1", **kwargs):
    async def request():
        transport = httpx.ASGITransport(app=app, client=(host, 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)

    return asyncio.run(request())


def test_product_prompt_prefers_file_tools_for_changes_and_readback():
    prompt = build_system_prompt()
    assert "已有文件用 read_file → edit_file，新建文件用 write_file" in prompt
    assert "改完用 read_file 读回目标行，或用 grep" in prompt
    assert "文件工具拒绝或失败时，不用 shell 绕过" in prompt
    assert "只有任务确实需要执行 pytest、编译、运行程序、执行技能脚本或 Git 操作时" in prompt


def test_409_body_is_unchanged_but_logged_with_allowlisted_fields(caplog):
    app = FastAPI()
    app.add_middleware(EvaluationConflictDiagnosticsMiddleware)
    sensitive = "fake-secret-do-not-log"
    detail = {
        "success": False,
        "error": {"code": "HITL_WRITER_BUSY", "message": sensitive, "status": "running"},
        "resume": {"token": sensitive},
        "other": sensitive,
    }

    @app.post("/sessions/{sid}/resume")
    async def resume(sid: str):
        raise HTTPException(409, detail=detail)

    with caplog.at_level(logging.INFO, logger="app.conflict_diagnostics"):
        response = _request(app, "POST",
            "/sessions/private-session-id/resume?token=private-query",
            headers={"Authorization": "Bearer private-header"},
        )
    assert response.status_code == 409
    assert response.json() == {"detail": detail}
    record, = [r.message for r in caplog.records if r.name == "app.conflict_diagnostics"]
    assert "route=/sessions/{sid}/resume" in record
    assert '"code": "HITL_WRITER_BUSY"' in record
    assert '"status": "running"' in record
    assert '"message": "[redacted]"' in record
    for forbidden in (sensitive, "private-session-id", "private-query", "private-header"):
        assert forbidden not in record


def test_non_loopback_409_does_not_log(caplog):
    app = FastAPI()
    app.add_middleware(EvaluationConflictDiagnosticsMiddleware)

    @app.get("/")
    async def conflict():
        raise HTTPException(409, detail={"code": "CONFLICT"})

    with caplog.at_level(logging.INFO, logger="app.conflict_diagnostics"):
        assert _request(app, "GET", "/", host="192.0.2.2").status_code == 409
    assert not any(r.name == "app.conflict_diagnostics" for r in caplog.records)


def test_large_chunked_409_forwards_original_chunks_without_logging_content(caplog):
    chunks = [b"x" * _MAX_BODY_BYTES, b"secret-tail"]
    sent = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):
        await send({
            "type": "http.response.start", "status": 409,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": chunks[0], "more_body": True})
        assert sent[-1]["body"] == chunks[0]
        await send({"type": "http.response.body", "body": chunks[1]})

    with caplog.at_level(logging.INFO, logger="app.conflict_diagnostics"):
        asyncio.run(EvaluationConflictDiagnosticsMiddleware(app)(
            {"type": "http", "client": ("::1", 12345)}, receive, send,
        ))
    assert [m["body"] for m in sent if "body" in m] == chunks
    record, = [r.message for r in caplog.records if r.name == "app.conflict_diagnostics"]
    assert "[large body omitted]" in record
    assert "secret-tail" not in record


def test_unknown_code_is_redacted_too(caplog):
    app = FastAPI()
    app.add_middleware(EvaluationConflictDiagnosticsMiddleware)

    @app.get("/")
    async def conflict():
        raise HTTPException(409, detail={"error": {"code": "TOKEN_CAN_LOOK_LIKE_AN_ERROR"}})

    with caplog.at_level(logging.INFO, logger="app.conflict_diagnostics"):
        assert _request(app, "GET", "/").status_code == 409
    record, = [r.message for r in caplog.records if r.name == "app.conflict_diagnostics"]
    assert '"code": "[redacted]"' in record
    assert "TOKEN_CAN_LOOK_LIKE_AN_ERROR" not in record


def test_conflict_diagnostics_require_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("PINPROOF_EVAL_LOG_409", raising=False)
    assert not enabled_for_evaluation()
    monkeypatch.setenv("PINPROOF_EVAL_LOG_409", "0")
    assert not enabled_for_evaluation()
    monkeypatch.setenv("PINPROOF_EVAL_LOG_409", "1")
    assert enabled_for_evaluation()
