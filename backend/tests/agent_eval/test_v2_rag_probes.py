"""RAG fixture adapter self-tests. All indexing and model responses are doubles."""
from __future__ import annotations
import json
import re
from email.parser import BytesParser
from email import policy

import httpx
import pytest
from . import eval_v2_rag_probes as rag
from .test_v2_state_pressure import outside, response, frames, call, base

CONFIG={"embedding_model":"synthetic","embedding_base_url":"http://127.0.0.1:1","embedding_api_key":"fixture-only"}

def multipart(req):
    msg=BytesParser(policy=policy.default).parsebytes(b"Content-Type: "+req.headers["content-type"].encode()+b"\r\nMIME-Version: 1.0\r\n\r\n"+req.content)
    parts={p.get_param("name",header="content-disposition"):p for p in msg.iter_parts()}
    return parts["kb_id"].get_payload(decode=True).decode(),parts["file"].get_filename(),parts["file"].get_payload(decode=True)

def handler_factory(case,wrong=False):
    kbs={}
    documents={}
    def handler(req):
        path=req.url.path
        if path.endswith("/kb/upload"):
            kb,title,content=multipart(req)
            did="doc-"+str(len(documents)+1)
            if title.endswith(".pdf"):
                import fitz
                with fitz.open(stream=content,filetype="pdf") as pdf:
                    text="\n".join(p.get_text() for p in pdf)
            else:
                text=content.decode()
            documents[did]={"doc_id":did,"kb_id":kb,"title":title,"content":content,"text":text,"status":"indexed","chunk_count":1,"error_message":""}
            kbs[kb].append(did)
            return response({"doc_id":did})
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/kb/collections") and req.method=="POST":
            kb="kb-"+str(len(kbs)+1)
            kbs[kb]=[]
            return response({"id":kb})
        if path.endswith("/kb/list"):
            ids=kbs[req.url.params["kb_id"]]
            return response({"documents":[{k:v for k,v in documents[i].items() if k not in {"content","text"}} for i in ids]})
        if path.endswith("/chunks") and "/kb/documents/" in path:
            d=documents[path.split("/")[-2]]
            return response({"doc_id":d["doc_id"],"kb_id":d["kb_id"],"chunks":[{"content":d["text"]}]})
        if path.endswith("/file") and "/kb/documents/" in path:
            d=documents[path.split("/")[-2]]
            if not d["title"].endswith(".pdf"):
                return httpx.Response(404)
            return httpx.Response(200,content=d["content"])
        if path.endswith("/kb/delete"):
            did=body["doc_id"]
            kbs[documents[did]["kb_id"]].remove(did)
            return response({})
        if path.endswith("/chat"):
            active=[documents[i] for kb in body["kb_ids"] for i in kbs[kb]]
            rows=[]
            facts={}
            cites={}
            for n,d in enumerate(active,1):
                title=d["title"]
                text=d["text"]
                if title=="synth-c3.md":continue
                value=re.search(r"(?:CLOCK_TAG|UART_TAG|CALIBRATION_TAG) = (FIX-[A-F0-9]{20})",text).group(1)
                key={"clock.md":"clock","uart.md":"uart","rev-a.md":"old","rev-b.md":"current"}.get(title,"tag")
                sid="src"+str(n)
                row={"id":sid,"doc":d["doc_id"],"kb_id":d["kb_id"],"title":title,
                     "content":text,"small_chunk_text":text,"source_version":{"doc_id":d["doc_id"],"kb_id":d["kb_id"],
                     "content_sha256":rag.digest(text.encode()),"small_chunk_text_sha256":rag.digest(text.encode())}}
                if title.endswith(".pdf"):row.update(page_start=2,page_end=2,is_pdf=True)
                rows.append(row)
                facts[key]=value
                cites[key]="["+sid+"]"
            if wrong and facts:
                next_key=next(iter(facts))
                cites[next_key]="[src999]"
            ev=call("search_docs",{"query":"synthetic"}, {"results":rows})
            ev.extend({"type":"source",**r,"doc_id":r["doc"]} for r in rows)
            ev.extend([{"type":"text","content":json.dumps({"facts":facts,"citations":cites})},{"type":"done","success":True,"completed":True}])
            return frames(ev)
        return base(req,body)
    return handler

@pytest.mark.parametrize("case",sorted(rag.IDS|rag.PRESSURE_IDS))
def test_synthetic_corpus_end_to_end_harness(case,outside):
    r=rag.run_case(case,"http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler_factory(case)),config=CONFIG,index_timeout=1)
    assert r["outcome"]==("pass" if case in rag.STRICT_IDS else "probe_pass"),r
    assert r["full_agent_success"] is None
    assert r["evidence"]["created_kbs"]
    if case in {"R08","ST09"}:
        assert r["evidence"]["old_doc"]!=r["evidence"]["new_doc"]
        assert len(r["runs"])==4
    if case=="ST08":
        assert len(r["runs"])==3 and len(r["evidence"]["deleted_doc_ids"])==1

def test_wrong_source_id_fails_even_with_correct_answer(outside):
    r=rag.run_case("R03","http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler_factory("R03",True)),config=CONFIG,index_timeout=1)
    assert r["outcome"]=="fail"
    assert "citation" in r["failures"][0]

def test_pdf_fact_is_only_on_second_page():
    import fitz
    with fitz.open(stream=rag.pdf_fixture("FIX-SECOND","FIX-FIRST"),filetype="pdf") as pdf:
        assert len(pdf)==2 and "FIX-SECOND" not in pdf[0].get_text() and "FIX-SECOND" in pdf[1].get_text()
