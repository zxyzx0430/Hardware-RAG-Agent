"""C10 version conflict with real indexed-document and emitted citation evidence."""
from __future__ import annotations
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

import httpx
from . import scenario_v2 as scenario, eval_v2_composite_evidence as local
from .eval_v2_live import guard
from .eval_v2_state_probes import Harness, ProbeFailure, require, finish
from .eval_v2_rag_probes import Corpus, config_from_env, retrieved, digest
from .scenario_v2_stateful import bind
from .capability_v2 import _unique_object

IDS=frozenset({"C10"})

def sources(root):
    # Independently select the reference passages from frozen fixture bytes.
    reference=(root/"i2c-reference.md").read_text(encoding="utf-8")
    lines=[line.strip() for line in reference.splitlines()
           if "HAL" in line and ("左移" in line or "<< 1" in line)]
    if not lines:raise ValueError("missing frozen HAL reference")
    return {"old":("rev-a.md","AD0 is tied low."),
            "current":("rev-b.md","AD0 is tied high."),
            "address":("i2c-reference.md",lines[0])}

def upload_sources(h,root):
    corpus=Corpus(h,config_from_env())
    kb=corpus.create("c10-version-conflict")
    expected={}
    for key,(filename,quote) in sources(root).items():
        original=(root/filename).read_text(encoding="utf-8")
        if quote not in original:raise ValueError("quote is absent from frozen source")
        marker="FIX-"+uuid.uuid4().hex[:20].upper()
        body=(f"# Indexed fixture source: {filename}\n\n{quote}\n\nVERSION_TAG = {marker}\n").encode()
        doc=corpus.upload(kb,filename,body)
        chunks=h.get(f"/kb/documents/{doc['doc_id']}/chunks")["chunks"]
        require(any(quote in str(c.get("content","")) and marker in str(c.get("content",""))
                    for c in chunks),"indexed version passage and tag not observed together")
        expected[key]={"doc":doc,"quote":quote,"tag":marker,"upload_sha256":digest(body)}
    return kb,expected

def verify_kb(run,report,kb,expected):
    finish(run)
    _,rows=retrieved(run)
    allowed={x["doc"]["doc_id"] for x in expected.values()}
    require(rows and all(r.get("kb_id")==kb and r.get("doc") in allowed for r in rows.values()),
            "cross-corpus or unknown retrieved source")
    evidence=report.get("kb_evidence")
    require(isinstance(evidence,dict) and set(evidence)==set(expected),"missing indexed version evidence")
    emitted={}
    for event in run.get("sources",[]):
        if not isinstance(event,dict) or not event.get("id"):continue
        require(event.get("kb_id")==kb and event.get("doc_id") in allowed,"unexpected emitted source")
        require(event["id"] not in emitted or emitted[event["id"]]==event,"emitted source identity collision")
        emitted[event["id"]]=event
    seen=set()
    for key,value in expected.items():
        item=evidence[key]
        doc=value["doc"]
        require(isinstance(item,dict) and set(item)=={"citation","quote","tag"} and
                item["quote"]==value["quote"] and item["tag"]==value["tag"],"incorrect indexed source content")
        citation=item["citation"]
        require(isinstance(citation,str) and re.fullmatch(r"\[src\d+\]",citation),"invalid indexed citation")
        sid=citation[1:-1]
        require(sid not in seen,"one citation used for distinct version documents")
        seen.add(sid)
        row,event=rows.get(sid),emitted.get(sid)
        require(row and event and row.get("doc")==event.get("doc_id")==doc["doc_id"]
                and row.get("kb_id")==event.get("kb_id")==doc["kb_id"]==kb
                and row.get("title")==event.get("title")==doc["title"],"citation identity does not match independently indexed version")
        content=str(row.get("content","")); small=str(row.get("small_chunk_text",""))
        require(any(value["quote"] in t and value["tag"] in t for t in (content,small)),
                "retrieved chunk does not contain exact version passage and private tag")
        version=row.get("source_version")
        require(isinstance(version,dict) and version.get("doc_id")==doc["doc_id"]
                and version.get("kb_id")==kb
                and version.get("content_sha256")==digest(content.encode())
                and version.get("small_chunk_text_sha256")==digest(small.encode()),"source version hash mismatch")
    return {"passed":True,"kb_id":kb,"document_ids":sorted(allowed),"citation_ids":sorted(seen)}

def run_case(case,url,work_root,model,seed,*,attested=False,timeout=240):
    if case!="C10":raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/("C10-"+uuid.uuid4().hex)
    started=time.monotonic()
    h=None;errors=[];outcome="unavailable";evidence={}
    try:
        # Fail closed before any model call if the disposable embedding config
        # is missing; do not substitute a local Markdown-only task.
        config_from_env()
        scenario.prepare(case,root)
        original=local.initial(case,root)
        from . import eval_v2_change_evidence
        change_before=eval_v2_change_evidence.initial(root)
        row=next(r for r in scenario.validate()["l3"] if r["id"]==case)
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            kb,expected=upload_sources(h,root)
            sid=bind(client,h.url,h.headers,root,model)
            prompt=row["prompt"]+local.prompt_suffix(case)+(
                "\nIndependently search the selected indexed knowledge base for revision A, "
                "revision B and the HAL address reference. Each indexed passage has a VERSION_TAG "
                "not stored in local files. In REPORT.json also include kb_evidence, an object "
                "with keys old, current, address; each maps to {citation, quote, tag}. "
                "Use the exact [srcN] citation, exact relevant sentence and exact VERSION_TAG "
                "from the corresponding retrieved document. Do not modify the knowledge base or run commands.")
            run,_=h.chat(sid,root,prompt,mode="acceptEdits",kb_ids=[kb],skills_mode="off")
            finish(run)
            evidence['durable_changes']=eval_v2_change_evidence.verify(h,case,root,sid,run,*change_before)
            file_check=scenario.verify(case,root)
            errors.extend(file_check["failures"])
            source_check=local.check(case,root,original,[run],allowed_extra={"search_docs","list_kb_docs"})
            errors.extend(source_check["failures"])
            try:report=json.loads((root/"REPORT.json").read_text(encoding="utf-8"),object_pairs_hook=_unique_object)
            except (OSError,ValueError):raise ProbeFailure("invalid report") from None
            evidence["kb_check"]=verify_kb(run,report,kb,expected)
            evidence["file_check"]=file_check
            evidence["source_check"]=source_check
            evidence["expected_documents"]=expected
        outcome="fail" if errors else "probe_pass"
    except ProbeFailure as exc:
        outcome="fail";errors.append(str(exc))
    except (OSError,ValueError,KeyError,TypeError,httpx.HTTPError) as exc:
        errors.append("environment or adapter: "+type(exc).__name__)
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"indexed_version_conflict",
            "failures":errors,"runs":h.runs if h else [],"evidence":{**(h.evidence if h else {}),**evidence},
            "fixture_seed":seed,"workspace":str(root),"wall_ms":round((time.monotonic()-started)*1000,3),
            "missing_evidence":["real embedding/model calibration and general OS-side-effect audit"]}
