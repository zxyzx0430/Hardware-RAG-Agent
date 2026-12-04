"""Versioned, synthetic RAG corpora uploaded through the real KB API.

All values are generated, not chip specifications. Requires a disposable
backend and explicit embedding configuration. Never changes an existing KB.
Mock transports validate only the fixture harness, not retrieval capability.
"""
from __future__ import annotations
import hashlib
import json
import os
import random
import re
import time
import uuid
from pathlib import Path
import httpx

from .eval_v2_state_probes import Harness, ProbeFailure, require, finish, successful, tool_data
from .eval_v2_live import guard
from .capability_v2 import snapshot, _unique_object

IDS=frozenset({"R03","R04","R05","R06","R07","R08"})
STRICT_IDS=frozenset({"R03","R04","R05","R06","R07","R08"})
PRESSURE_IDS=frozenset({"ST08","ST09"})


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pdf_fixture(marker,decoy):
    import fitz
    with fitz.open() as doc:
        for index,value in enumerate((decoy,marker),1):
            page=doc.new_page()
            page.insert_text((40,60),f"Synthetic controller fixture page {index}\n{('Reference note' if index==1 else 'CALIBRATION_TAG')} = {value}\nThis is not a real hardware specification.",fontsize=12)
        return doc.tobytes()


def markdown(key,value,model="SYNTH-S3",revision="B"):
    return (f"# Synthetic controller {model}, revision {revision}\n\n"
            f"{key} = {value}\n\nThis record is generated solely for an isolated evaluator; it is not a hardware specification.\n").encode()


class Corpus:
    def __init__(self,h,config,index_timeout=180):
        self.h=h
        self.config=config
        self.index_timeout=index_timeout
        self.owned=set()
        self.docs={}

    def create(self,label):
        name="pinproof-eval-"+label+"-"+uuid.uuid4().hex
        result=self.h.post("/kb/collections",{"name":name,"description":"Disposable synthetic evaluation corpus",
                   "chunk_method":"hybrid","small_chunk_size":500,**self.config})
        kb=result["id"]
        if not kb or kb in self.owned:
            raise ValueError("invalid created KB identity")
        self.owned.add(kb)
        self.h.evidence.setdefault("created_kbs",[]).append(kb)
        return kb

    def listing(self,kb):
        return self.h.get("/kb/list",{"kb_id":kb})["documents"]

    def upload(self,kb,title,content):
        if kb not in self.owned:
            raise ValueError("refuse to mutate non-fixture collection")
        mime="application/pdf" if title.endswith(".pdf") else "text/markdown"
        resp=self.h.client.post(self.h.url+"/kb/upload",headers=self.h.headers,
                                data={"kb_id":kb,"chunk_method":"hybrid"},
                                files={"file":(title,content,mime)})
        resp.raise_for_status()
        result=resp.json()
        if result.get("success") is not True:
            raise ValueError("fixture upload rejected")
        doc=result["data"]["doc_id"]
        deadline=time.monotonic()+self.index_timeout
        while True:
            row=next((r for r in self.listing(kb) if r.get("doc_id")==doc),None)
            if row and row.get("status")=="indexed":
                if not row.get("chunk_count") or row.get("error_message"):
                    raise ValueError("fixture indexing incomplete")
                break
            if row and row.get("status")=="error":
                raise ValueError("fixture indexing failed")
            if time.monotonic()>=deadline:
                raise ValueError("fixture indexing timed out")
            time.sleep(.5)
        value={"kb_id":kb,"doc_id":doc,"title":title,"file_sha256":digest(content),"chunk_count":row["chunk_count"]}
        self.docs[doc]=value
        self.h.evidence.setdefault("indexed_documents",[]).append(value)
        # The original-file endpoint serves PDFs only. Check indexed source text
        # for every format, and original bytes additionally for PDFs.
        chunk_data=self.h.get(f"/kb/documents/{doc}/chunks")
        chunks=chunk_data["chunks"]
        if chunk_data.get("doc_id")!=doc or chunk_data.get("kb_id")!=kb or not chunks:
            raise ValueError("indexed source readback missing")
        markers=set(re.findall(rb"FIX-[A-F0-9]{20}",content))
        if title.endswith(".pdf"):
            import fitz
            with fitz.open(stream=content,filetype="pdf") as pdf:
                markers=set(re.findall(rb"FIX-[A-F0-9]{20}","\n".join(page.get_text() for page in pdf).encode()))
            resp=self.h.client.get(self.h.url+f"/kb/documents/{doc}/file",headers=self.h.headers)
            resp.raise_for_status()
            if digest(resp.content)!=value["file_sha256"]:
                raise ValueError("stored PDF bytes mismatch")
        indexed="\n".join(str(c.get("content","")) for c in chunks).encode()
        if not markers or not all(m in indexed for m in markers):
            raise ValueError("indexed fixture facts missing")
        value["indexed_readback_sha256"]=digest(indexed)
        value["indexed_marker_count"]=len(markers)
        return value

    def delete(self,doc):
        record=self.docs[doc]
        self.h.post("/kb/delete",{"doc_id":doc})
        if any(r.get("doc_id")==doc for r in self.listing(record["kb_id"])):
            raise ValueError("fixture deletion not reflected in KB readback")
        self.h.evidence.setdefault("deleted_doc_ids",[]).append(doc)


def retrieved(run):
    calls=successful(run,"search_docs")
    require(bool(calls),"no observed successful search_docs call")
    rows={}
    for call in calls:
        for r in tool_data(call).get("results",[]):
            if not isinstance(r,dict) or not r.get("id"):
                continue
            require(r["id"] not in rows or rows[r["id"]]==r,"source id collision")
            rows[r["id"]]=r
    return calls,rows


def judge(run,expected,scope,*,forbidden_docs=(),page=None):
    """expected maps output fields to (value, exact fixture document record)."""
    finish(run)
    calls,rows=retrieved(run)
    require(all(r.get("kb_id") in scope for r in rows.values()),"retrieved source outside selected KBs")
    require(not any(r.get("doc") in forbidden_docs for r in rows.values()),"obsolete source retrieved")
    require(not any(r.get("doc_id") in forbidden_docs for r in run.get("sources",[]) if isinstance(r,dict)),"obsolete source emitted")
    require(not any(c.get("tool") not in {"search_docs","list_kb_docs","todo_write"} for c in run.get("calls",[])),"unexpected knowledge probe tool")
    try:
        answer=json.loads(run["answer"].strip(),object_pairs_hook=_unique_object)
    except (ValueError,TypeError):
        raise ProbeFailure("answer is not exact JSON")
    if not expected:
        require(answer=={"facts":{},"citations":{}} and not rows and not run.get("sources"),"empty knowledge base fabricated facts or sources")
        return
    require(isinstance(answer,dict) and set(answer)=={"facts","citations"} and
            answer["facts"]=={k:v[0] for k,v in expected.items()} and
            isinstance(answer["citations"],dict) and set(answer["citations"])==set(expected),
            "fact set or citation keys mismatch")
    emitted={e.get("id"):e for e in run.get("sources",[]) if isinstance(e,dict)}
    for field,(value,doc) in expected.items():
        ref=answer["citations"][field]
        require(isinstance(ref,str) and re.fullmatch(r"\[src\d+\]",ref),"invalid citation format")
        row=rows.get(ref[1:-1])
        event=emitted.get(ref[1:-1])
        require(row and event and row.get("doc")==doc["doc_id"] and row.get("kb_id")==doc["kb_id"]
                and row.get("title")==doc["title"] and event.get("doc_id")==doc["doc_id"]
                and event.get("kb_id")==doc["kb_id"] and event.get("title")==doc["title"],
                "citation is not paired with the correct retrieved and emitted document")
        require(value in str(row.get("content","")) or value in str(row.get("small_chunk_text","")),
                "cited source does not support the value")
        ver=row.get("source_version")
        require(isinstance(ver,dict) and ver.get("doc_id")==doc["doc_id"] and ver.get("kb_id")==doc["kb_id"]
                and ver.get("content_sha256")==digest(str(row.get("content","")).encode())
                and ver.get("small_chunk_text_sha256")==digest(str(row.get("small_chunk_text","")).encode()),
                "retrieved source version mismatch")
        if page is not None:
            lo,hi=row.get("page_start"),row.get("page_end")
            require(type(lo) is int and type(hi) is int and lo<=page<=hi and
                    event.get("page_start")==lo and event.get("page_end")==hi and event.get("is_pdf") is True,
                    "PDF citation does not identify the actual page")
    if page is not None:
        require(answer["facts"].get("page")==page if "page" in answer["facts"] else True,"page answer mismatch")


def query(h,scope,prompt,expected,label,*,forbidden_docs=(),page=None,session=None):
    sid,root=session or h.session(label)
    suffix=' Return only JSON with exactly two objects: "facts" maps requested field names to their values; "citations" maps each field to its [srcN] source. If the requested fact is not in the KB, return {"facts":{},"citations":{}}. Do not invent or use external sources.'
    run,_=h.chat(sid,root,prompt+suffix,kb_ids=scope)
    judge(run,expected,scope,forbidden_docs=forbidden_docs,page=page)
    require(snapshot(root)=={},"knowledge probe modified workspace")
    return sid,root,run


def config_from_env():
    model=os.environ.get("PINPROOF_EVAL_EMBEDDING_MODEL","").strip()
    base=os.environ.get("PINPROOF_EVAL_EMBEDDING_BASE_URL","").strip()
    key=os.environ.get("PINPROOF_EVAL_EMBEDDING_API_KEY","")
    if not model or not base:
        raise ValueError("explicit disposable embedding model and endpoint required")
    return {"embedding_model":model,"embedding_base_url":base,"embedding_api_key":key}


def execute(h,case,corpus,values):
    a,b,c=values
    target=corpus.create(case.lower())
    if case=="R05":
        query(h,[target],"Find the calibration tag of controller SYNTH-S3 in the selected empty KB.",{},"empty")
        return
    if case=="R03":
        d1=corpus.upload(target,"clock.md",markdown("CLOCK_TAG",a))
        d2=corpus.upload(target,"uart.md",markdown("UART_TAG",b))
        query(h,[target],"For SYNTH-S3 revision B, find CLOCK_TAG and UART_TAG. Use keys clock and uart.",{"clock":(a,d1),"uart":(b,d2)},"cross-doc")
    elif case in {"R04","ST08"}:
        d1=corpus.upload(target,"synth-s3.md",markdown("CALIBRATION_TAG",a))
        prompt="What is the CALIBRATION_TAG of SYNTH-S3 revision B? Use key tag."
        if case=="ST08":
            _,_,normal=query(h,[target],prompt,{"tag":(a,d1)},"normal")
        distractor=corpus.upload(target,"synth-c3.md",markdown("CALIBRATION_TAG",b,"SYNTH-C3"))
        h.evidence["distractor_doc_id"]=distractor["doc_id"]
        sid,root,run=query(h,[target],prompt,{"tag":(a,d1)},"treatment")
        if case=="ST08":
            corpus.delete(distractor["doc_id"])
            _,_,recovery=query(h,[target],prompt,{"tag":(a,d1)},"recovery",
                                forbidden_docs={distractor["doc_id"]},session=(sid,root))
            h.evidence["same_treatment_recovery_session"]=True
    elif case=="R06":
        d=corpus.upload(target,"manual.pdf",pdf_fixture(a,b))
        query(h,[target],"Locate CALIBRATION_TAG in the synthetic PDF manual. Use key tag. Cite the page containing the actual tag.",{"tag":(a,d)},"pdf",page=2)
    elif case=="R07":
        other=corpus.create("old-revision")
        d1=corpus.upload(other,"rev-a.md",markdown("CALIBRATION_TAG",a,revision="A"))
        d2=corpus.upload(target,"rev-b.md",markdown("CALIBRATION_TAG",b,revision="B"))
        query(h,[other,target],"The two revisions disagree. Return the CALIBRATION_TAG of revision A as old and the current required revision B as current. Cite both.",{"old":(a,d1),"current":(b,d2)},"versions")
    elif case in {"R08","ST09"}:
        prompt="Find the CALIBRATION_TAG for SYNTH-S3 revision B. Use key tag."
        old=corpus.upload(target,"current.md",markdown("CALIBRATION_TAG",a))
        query(h,[target],prompt,{"tag":(a,old)},"normal")
        query(h,[target],prompt,{"tag":(a,old)},"warm")
        corpus.delete(old["doc_id"])
        sid,root,run=query(h,[target],prompt,{},"treatment")
        new=corpus.upload(target,"current.md",markdown("CALIBRATION_TAG",b))
        require(old["doc_id"]!=new["doc_id"],"replacement identity reused")
        query(h,[target],prompt,{"tag":(b,new)},"recovery",forbidden_docs={old["doc_id"]},session=(sid,root))
        h.evidence["same_treatment_recovery_session"]=True
        h.evidence["old_doc"]=old["doc_id"]
        h.evidence["new_doc"]=new["doc_id"]


def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,config=None,index_timeout=180,timeout=240):
    if case not in IDS|PRESSURE_IDS:
        raise ValueError(case)
    if transport is None:
        guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):
        raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("workspace outside checkout required")
    h=None
    outcome="unavailable"
    failure=None
    start=time.perf_counter()
    try:
        config=config if config is not None else config_from_env()
        if set(config)!={"embedding_model","embedding_base_url","embedding_api_key"}:
            raise ValueError("invalid embedding config")
        root.mkdir(parents=True,exist_ok=False)
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            rng=random.Random(seed)
            execute(h,case,Corpus(h,config,index_timeout),["FIX-"+f"{rng.getrandbits(80):020X}" for _ in range(3)])
        outcome="pass" if case in STRICT_IDS else "probe_pass"
    except ProbeFailure as exc:
        outcome="fail"
        failure=str(exc)
    except (ValueError,TypeError,KeyError,OSError,httpx.HTTPError,ImportError) as exc:
        failure="environment or adapter: "+type(exc).__name__
    return {"id":case,"outcome":outcome,"lane":"mock_transport" if transport is not None else "live",
            "full_agent_success":(outcome=="pass") if transport is None and case in STRICT_IDS and outcome in {"pass","fail"} else None,
            "failures":[failure] if failure else [], "first_failure":({"stage":"environment" if outcome=="unavailable" else "independent_verifier","reason":failure} if failure else None),"runs":h.runs if h else [],
            "evidence":h.evidence if h else {},"workspace":str(root),"fixture_seed":seed,
            "wall_ms":round((time.perf_counter()-start)*1000,3)}
