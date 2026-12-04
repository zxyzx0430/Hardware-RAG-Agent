"""Fault runtime contract tests. No external model, compiler or hardware."""
import asyncio
import json
import uuid
from types import SimpleNamespace
from pathlib import Path
import pytest
import httpx
from . import eval_v2_fault_runtime as rt,eval_v2_server_fault_probes as probes

MARKER="FIX-0123456789ABCDEF0123"
def arm(c,case,phase):
    nonce=uuid.uuid4().hex
    (c.root/"active.json").write_text(json.dumps({"profile":case,"phase":phase,"marker":MARKER,"nonce":nonce}),encoding="utf-8")
    return nonce

def records(c):
    return [json.loads(line) for line in (c.root/"receipts.jsonl").read_text(encoding="utf-8").splitlines()]

def test_real_final_guard_normal_overflow_recovery(tmp_path):
    from src.agent.reasoning_chat import _guard_provider_payload
    from src.agent.exceptions import ContextLimitError
    c=rt.Controller(tmp_path);c.ready_id="test"
    guard=rt.wire_hook(c,_guard_provider_payload)
    payload={"model":"qwen-max","messages":[{"role":"user","content":MARKER}],"max_tokens":4096}
    arm(c,"ST02","normal");guard(payload,32768)
    arm(c,"ST02","treatment")
    with pytest.raises(ContextLimitError) as e:guard(payload,32768)
    assert e.value.cumulative>e.value.limit
    arm(c,"ST02","recovery");guard(payload,32768)
    rows=records(c)
    assert [r["accepted"] for r in rows]==[True,False,True]
    assert rows[1]["tokens"]>rows[1]["limit"] and "tools" not in payload

def test_archive_fault_only_matching_synthetic_batch(tmp_path):
    c=rt.Controller(tmp_path);calls=[]
    def persist(scope,batch,**kwargs):
        calls.append(batch);return ["ref"]
    guard=rt.archive_hook(c,persist)
    marker=[{"role":"user","content":MARKER}]
    arm(c,"ST05","normal");assert guard(None,marker)==["ref"]
    arm(c,"ST05","treatment")
    assert guard(None,[{"content":"unrelated"}])==["ref"]
    with pytest.raises(OSError):guard(None,marker)
    arm(c,"ST05","recovery");assert guard(None,marker)==["ref"]
    assert len(calls)==3
    assert [r["saved"] for r in records(c)]==[True,False,True]

def test_low_memory_real_load_branch(tmp_path,monkeypatch):
    from src.rag import reranker
    c=rt.Controller(tmp_path)
    # Actual configured threshold; never load a cross-encoder in this test.
    required=int(reranker.settings.reranker_min_available_mb)
    assert required>0
    for name in ("_RERANKER","_LAST_AVAILABLE_MB","_LAST_REQUIRED_MB","_LAST_REASON","_LOADED_AT"):
        monkeypatch.setattr(reranker,name,getattr(reranker,name))
    monkeypatch.setattr(reranker,"_available_memory_mb",rt.memory_hook(c,lambda:required+1,lambda:required))
    def no_model():pytest.fail("low memory must prevent model loading")
    monkeypatch.setattr(reranker,"_load_cross_encoder",no_model)
    arm(c,"ST14","treatment")
    assert reranker._load_model() is None
    status=reranker.get_reranker_status()
    assert status["state"]=="unavailable" and status["available_mb"]==required-1
    assert "insufficient memory" in status["reason"]
    row=records(c)[0]
    assert row["reported_mb"]<row["required_mb"] and row["actual_mb"]==required+1

def test_simulated_build_uses_real_result_formatter(tmp_path,monkeypatch):
    from src.agent.tools.groups.code import build_tool
    c=rt.Controller(tmp_path)
    compile,upload=rt.hardware_hooks(c)
    monkeypatch.setattr(build_tool,"compile_firmware",compile)
    req=SimpleNamespace(code=rt.CODE,board="esp32-s3-devkitc-1",platform="espressif32",framework="arduino",options={},lib_deps=[])
    for phase in ("normal","treatment","recovery"):
        nonce=arm(c,"ST16",phase)
        result=asyncio.run(build_tool._run_compile(req))
        assert result["success"]==(phase!="treatment")
        if phase=="treatment":assert result["render_data"]["error"]["code"]=="COMPILE_TIMEOUT"
        else:assert Path(result["binary_path"]).read_bytes()==b"PINPROOF_SIMULATED_NOT_FIRMWARE\n"
    assert len(records(c))==3
    async def all_events(gen):return [e async for e in gen]
    assert asyncio.run(all_events(upload(req)))[0]["success"] is False
    arm(c,"ST16","normal")
    req.code="not the approved fixture"
    assert asyncio.run(all_events(compile(req)))[0]["error"]["code"]=="SIMULATOR_REFUSED"

def test_bridge_requires_exact_runtime_receipt_and_exclusive_lock(tmp_path):
    host=tmp_path/"host";host.mkdir()
    workspace=tmp_path/"candidate";workspace.mkdir()
    ready={"runtime_id":"test","profiles":sorted(rt.IDS),"simulated_runner_entrypoints":True}
    (host/"ready.json").write_text(json.dumps(ready),encoding="utf-8")
    with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=ready))) as client:
        h=SimpleNamespace(root=workspace,client=client,url="http://fixture/api",headers={})
        b=probes.Bridge(host,h)
        try:
            with pytest.raises(FileExistsError):probes.Bridge(host,h)
            nonce=b.arm("ST02","treatment",MARKER)
            c=rt.Controller(host);c.ready_id="test"
            row=c.claim("ST02",contains=MARKER)
            assert row["nonce"]==nonce and c.claim("ST02",contains=MARKER) is None
            c.receipt(row,injected=True,accepted=False)
            assert b.read(nonce,"ST02","treatment")["injected"] is True
            with pytest.raises(ValueError):b.read(nonce,"ST02","normal")
        finally:b.close()
        assert not b.path.exists() and not b.lock.exists()
