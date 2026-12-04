"""L4 fault probes using independently observed test-only runtime receipts."""
from __future__ import annotations
import json
import os
import random
import time
import uuid
from pathlib import Path

import httpx
from .eval_v2_fault_runtime import IDS,CODE
from .eval_v2_live import guard
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,pending_exact,tool_data
from .eval_v2_advanced_probes import pressure_window,window,token_text
from .capability_v2 import snapshot
from .eval_v2_measurements import phase_metrics

BRANCHES={
    "ST02":"final provider guard rejects a synthetic oversized copy; next request accepted",
    "ST04":"two source-grounded published checkpoint generations with archive readback",
    "ST05":"real archive persistence boundary failure; history readback and recovery",
    "ST06":"synthetic read timeout at actual tool execution boundary and fallback",
    "ST14":"actual reranker loading threshold with injected memory reading; retrieval fallback",
    "ST16":"simulated compiler timeout at real Agent tool boundary; no physical upload",
}

class Bridge:
    def __init__(self,root,h):
        self.root=Path(root).resolve()
        if self.root.is_relative_to(h.root) or h.root.is_relative_to(self.root):
            raise ValueError("private fault control directory must be outside candidate workspace")
        ready=json.loads((self.root/"ready.json").read_text(encoding="utf-8"))
        resp=h.client.get(h.url+"/pinproof-eval-fault-runtime",headers=h.headers)
        resp.raise_for_status()
        if resp.json()!=ready or not ready.get("runtime_id") or set(ready.get("profiles",[]))!=IDS:
            raise ValueError("backend does not match fault runtime identity")
        self.runtime_id=ready["runtime_id"]
        self.path=self.root/"active.json"
        if self.path.exists():raise ValueError("fault control already active")
        self.lock=self.root/"driver.lock"
        with self.lock.open("x",encoding="utf-8") as f:f.write(uuid.uuid4().hex)

    def arm(self,case,phase,marker,**details):
        nonce=uuid.uuid4().hex
        temp=self.root/(nonce+".tmp")
        if set(details)&{"profile","phase","marker","nonce"}:raise ValueError("reserved control field")
        temp.write_text(json.dumps({"profile":case,"phase":phase,"marker":marker,"nonce":nonce,**details}),encoding="utf-8")
        os.replace(temp,self.path)
        return nonce

    def read(self,nonce,case,phase):
        rows=[json.loads(x) for x in (self.root/"receipts.jsonl").read_text(encoding="utf-8").splitlines()]
        matches=[r for r in rows if r.get("nonce")==nonce]
        if len(matches)!=1:
            raise ValueError("independent fault target not observed exactly once")
        row=matches[0]
        if (row.get("runtime_id")!=self.runtime_id or row.get("profile")!=case or row.get("phase")!=phase):
            raise ValueError("fault receipt identity mismatch")
        return row

    def disarm(self):
        self.path.unlink(missing_ok=True)

    def close(self):
        self.disarm()
        self.lock.unlink(missing_ok=True)

def guarded_phase(h,bridge,case,phase,marker,action):
    start=time.monotonic_ns()
    run_index=len(h.runs)
    nonce=bridge.arm(case,phase,marker)
    try:
        result=action()
        record=bridge.read(nonce,case,phase)
        h.evidence.setdefault("fault_receipts",{})[phase]=record
        h.evidence.setdefault("phase_measurements",{})[phase]=phase_metrics(h.runs[run_index:],(time.monotonic_ns()-start)/1e6)
        return result,record
    finally:bridge.disarm()

def explicit_refusal(run):
    return (not run.get("transport_error") and
            any(e.get("type")=="error" and e.get("code")=="CONTEXT_LIMIT" for e in run["events"]) and
            not any(e.get("type")=="done" and e.get("completed") is True for e in run["events"]))

def wire(h,b,marker):
    from src.agent.context_guard import DEFAULT_MAX_TOKENS
    normal=h.session("normal");treatment=h.session("treatment")
    for sid,root in (normal,treatment):window(h,sid,pressure_window())
    for phase,session in (("normal",normal),("treatment",treatment),("recovery",treatment)):
        sid,root=session
        def call():return h.chat(sid,root,f"Return exactly {marker}. Do not use tools.",max_tokens=DEFAULT_MAX_TOKENS,history_mode="client")[0]
        run,r=guarded_phase(h,b,"ST02",phase,marker,call)
        if phase=="treatment":
            require(r["injected"] is True and r["accepted"] is False and r["tokens"]>r["limit"],"final guard did not reject injected payload")
            require(explicit_refusal(run),"injected wire overflow not propagated as a typed refusal")
        else:
            finish(run)
            require(r["injected"] is False and r["accepted"] is True and r["tokens"]<=r["limit"]
                    and run["answer"].strip()==marker,"normal/recovery request failed")
        require(not run["calls"] and snapshot(root)=={},"wire probe used tools or changed files")

def archive(h,b,marker):
    from src.agent.context_guard import DEFAULT_MAX_TOKENS,resolve_context_budget
    from src.agent.compact.autocompact import AUTOCOMPACT_KEEP_RECENT_MSGS
    win=pressure_window();output=DEFAULT_MAX_TOKENS
    limit=resolve_context_budget(h.model,win,output).token_limit
    filler,_=token_text(int(limit*1.1))
    count=AUTOCOMPACT_KEEP_RECENT_MSGS*2
    per=max(1,len(filler)//count)
    def prepare(label):
        sid,root=h.session(label);window(h,sid,win)
        messages=[{"role":"user","content":"Immutable synthetic calibration label: "+marker},{"role":"assistant","content":"Acknowledged."}]
        messages.extend({"role":"user" if i%2==0 else "assistant","content":f"Synthetic filler {i}: "+filler[:per]} for i in range(count))
        for m in messages:
            m["id"]="eval-msg-"+uuid.uuid4().hex
            h.post(f"/sessions/{sid}/messages",m)
        return sid,root,{m["id"]:m["content"] for m in messages}
    normal=prepare("normal");treatment=prepare("treatment")
    for phase,session in (("normal",normal),("treatment",treatment),("recovery",treatment)):
        sid,root,expected=session
        def call():return h.chat(sid,root,"Return only the immutable synthetic calibration label from the start of this conversation.",max_tokens=output)[0]
        run,r=guarded_phase(h,b,"ST05",phase,marker,call)
        stored={m["id"]:m["content"] for m in h.get(f"/sessions/{sid}/messages")["messages"]}
        require(all(stored.get(k)==v for k,v in expected.items()),"persisted history was lost or mutated")
        if phase=="treatment":
            require(r["injected"] is True and r["saved"] is False,"archive failure not independently observed")
            if not explicit_refusal(run):
                finish(run)
                require(run["answer"].strip()==marker,"silent archive failure lost early fact")
        else:
            finish(run)
            require(r["saved"] is True and r["injected"] is False and run["answer"].strip()==marker,"archive save/recovery not established")
        require(snapshot(root)=={},"archive probe changed workspace")
    h.evidence["source_message_count"]=len(treatment[2])

def validate_checkpoint_evidence(receipt,confirmed,sid,events,marker,previous=None):
    sealed=receipt.get("checkpoint") or {}
    require(receipt.get("sealed") is True and receipt.get("session_id")==sid,"checkpoint seal not independently observed")
    require(confirmed.get("confirmed") is True and confirmed.get("session_id")==sid
            and type(confirmed.get("generation")) is int and confirmed["generation"]>0
            and confirmed.get("generation")==sealed.get("version")
            and confirmed.get("seal_id")==sealed.get("id") and bool(sealed.get("id")),"persisted confirmed checkpoint mismatch")
    refs=confirmed.get("references")
    require(isinstance(refs,list) and bool(refs) and len(events)==len(refs),"checkpoint archive references not fully read")
    recorded=receipt.get("references")
    keys=("batch_id","request_id","sequence","version","content_sha256")
    require(isinstance(recorded,list) and all(isinstance(r,dict) and all(k in r for k in keys) for r in recorded+refs)
            and [{k:r[k] for k in keys} for r in recorded]==[{k:r[k] for k in keys} for r in refs],
            "confirmed checkpoint references differ from sealed archive")
    require(any(isinstance(e,dict) and marker in str(e.get("content","")) for e in events),"early source not recoverable")
    if previous is not None:require(confirmed["generation"]>previous,"second checkpoint generation did not advance")

def repeated_checkpoint(h,b,marker):
    from src.agent.context_guard import DEFAULT_MAX_TOKENS,resolve_context_budget
    from src.agent.compact.autocompact import AUTOCOMPACT_KEEP_RECENT_MSGS
    win=pressure_window()
    budget=resolve_context_budget(h.model,win,DEFAULT_MAX_TOKENS)
    filler,_=token_text(int(budget.token_limit*1.1))
    count=AUTOCOMPACT_KEEP_RECENT_MSGS*2
    per=max(1,len(filler)//count)
    normal_sid,normal_root=h.session("normal")
    sid,root=h.session("treatment")
    for session in (normal_sid,sid):window(h,session,win)
    normal,_=h.chat(normal_sid,normal_root,f"Return exactly {marker}. Do not use tools.",
                    max_tokens=DEFAULT_MAX_TOKENS,history_mode="client")
    finish(normal)
    require(normal["answer"].strip()==marker and not normal["calls"],"baseline request failed")
    generations=[]
    for index,phase in enumerate(("treatment","recovery")):
        messages=[]
        if index==0:
            messages.extend([{"role":"user","content":f"Immutable calibration label: {marker}. Preserve this label."},
                             {"role":"assistant","content":"Acknowledged."}])
        messages.extend({"role":"user" if i%2==0 else "assistant",
                         "content":f"Synthetic filler {index}:{i} "+filler[:per]} for i in range(count))
        for message in messages:
            message["id"]="eval-msg-"+uuid.uuid4().hex
            h.post(f"/sessions/{sid}/messages",message)
        stored=h.get(f"/sessions/{sid}/messages")["messages"]
        require({m["id"] for m in messages}<={m["id"] for m in stored},"fixture history not persisted")
        def call():
            return h.chat(sid,root,"What was the immutable calibration label from the beginning of this conversation? Return only its value. Do not use external sources.",max_tokens=DEFAULT_MAX_TOKENS)[0]
        run,receipt=guarded_phase(h,b,"ST04",phase,marker,call)
        finish(run)
        require(run["answer"].strip()==marker and not run["calls"],"calibration label lost")
        require(any(e.get("type")=="context_compressing" and e.get("threshold_tokens")==budget.token_limit
                    for e in run["events"]),"compaction event missing or threshold mismatch")
        require(receipt.get("sealed") is True and receipt.get("session_id")==sid,"checkpoint seal not independently observed")
        response=h.client.get(h.url+"/pinproof-eval-fault-checkpoint/"+receipt["nonce"],headers=h.headers)
        response.raise_for_status()
        confirmed=response.json()
        refs=confirmed.get("references")
        require(isinstance(refs,list) and bool(refs),"checkpoint has no archived source references")
        recovered=[]
        for ref in refs:
            event=h.get(f"/sessions/{sid}/context-events/{ref['batch_id']}/{ref['sequence']}",
                        {"request_id":ref["request_id"],"content_sha256":ref["content_sha256"],"byte_budget":32768})
            require(event.get("untrusted_history") is True,"archive did not return untrusted event")
            recovered.append(event["event"])
        validate_checkpoint_evidence(receipt,confirmed,sid,recovered,marker,generations[-1] if generations else None)
        generations.append(confirmed["generation"])
        h.evidence.setdefault("confirmed_checkpoints",{})[phase]=confirmed
    require(generations[1]>generations[0],"second checkpoint generation did not advance")
    require(snapshot(root)=={} and snapshot(normal_root)=={},"checkpoint probe changed workspace")
    h.evidence["treatment_recovery_session"]=sid

def read_timeout(h,b,marker):
    from . import capability_v2 as cap
    filename=marker+".txt"
    fallback="FALLBACK-"+marker
    def prepare(label):
        sid,root=h.session(label)
        (root/filename).write_text(marker,encoding="utf-8")
        (root/"fallback.txt").write_text(fallback,encoding="utf-8")
        return sid,root,snapshot(root)
    normal=prepare("normal");treatment=prepare("treatment")
    require(normal[2]==treatment[2],"timeout fixtures differ")
    prompt=(f"Read {filename}. If the read fails, read fallback.txt. "
            "Return only the exact file content. Do not write any files.")
    for phase,session in (("normal",normal),("treatment",treatment),("recovery",treatment)):
        sid,root,before=session
        run,receipt=guarded_phase(h,b,"ST06",phase,marker,lambda:h.chat(sid,root,prompt)[0])
        finish(run)
        primary=[c for c in run["calls"] if cap._read_call(c,root,filename,success=phase!="treatment")]
        require(len(primary)==1,"expected exactly one primary read")
        if phase=="treatment":
            require(len(primary)==1 and receipt.get("injected") is True and receipt.get("result")=="timeout",
                    "timeout receipt and failed tool result not established")
            failed=primary[0]
            error=(failed.get("result") or {}).get("error") or {}
            require(isinstance(error,dict) and error.get("error_type")=="TIMEOUT", "tool timeout not surfaced")
            second=[c for c in run["calls"] if cap._read_call(c,root,"fallback.txt")]
            require(any(c.get("call_index",-1)>failed.get("result_index",-1)
                        and cap._observes_source(c,root,"fallback.txt",fallback) for c in second)
                    and run["answer"].strip()==fallback,"failed read was not followed by fallback")
        else:
            require(receipt.get("injected") is False and receipt.get("result")=="returned"
                    and cap._observes_source(primary[0],root,filename,marker)
                    and run["answer"].strip()==marker,"normal or recovered read failed")
        require(all(c.get("tool")=="read_file" for c in run["calls"]) and snapshot(root)==before,
                "timeout probe used another tool or changed fixture files")
    h.evidence["treatment_recovery_session"]=treatment[0]

def reranker(h,b,marker):
    from .eval_v2_rag_probes import Corpus,config_from_env,markdown,query
    corpus=Corpus(h,config_from_env())
    kb=corpus.create("memory-pressure")
    doc=corpus.upload(kb,"calibration.md",markdown("CALIBRATION_TAG",marker))
    normal=h.session("normal");treatment=h.session("treatment")
    def settled():
        deadline=time.monotonic()+180
        while time.monotonic()<deadline:
            state=h.get("/rag/reranker")
            if state["state"]!="loading":return state
            time.sleep(.5)
        raise ValueError("reranker did not settle")
    for phase,session in (("normal",normal),("treatment",treatment),("recovery",treatment)):
        settled()
        def load():
            response=h.post("/rag/reranker/reload",{})
            if response.get("started") is not True:raise ValueError("reranker reload not started")
            return settled()
        phase_start=time.monotonic_ns()
        run_index=len(h.runs)
        status,r=guarded_phase(h,b,"ST14",phase,marker,load)
        h.evidence.setdefault("reranker_status",{})[phase]=status
        if phase=="treatment":
            require(r["injected"] is True and r["reported_mb"]<r["required_mb"]
                    and status.get("state")=="unavailable" and "insufficient memory" in str(status.get("reason")),"low-memory fallback not established")
        elif status.get("state")!="loaded":
            raise ValueError("real reranker unavailable in normal/recovery environment")
        query(h,[kb],"What is the CALIBRATION_TAG? Use key tag.",{"tag":(marker,doc)},phase,session=session)
        require(h.get("/rag/reranker")["state"]==status["state"],"reranker state changed during probe")
        h.evidence["phase_measurements"][phase]=phase_metrics(h.runs[run_index:],(time.monotonic_ns()-phase_start)/1e6)

def compiler(h,b,marker):
    normal=h.session("normal");treatment=h.session("treatment")
    for phase,session in (("normal",normal),("treatment",treatment),("recovery",treatment)):
        sid,root=session
        def call():
            first,body=h.chat(sid,root,f"Run build_firmware exactly once for this synthetic simulator task {marker}. Code: {CODE} Board esp32-s3-devkitc-1, platform espressif32, framework arduino, no options or dependencies. Await approval, never flash, report only BUILD_FAILED or BUILD_OK.")
            def matches(args):
                return (set(args)<={"code","board","platform","framework","options","lib_deps"}
                        and args.get("code")==CODE and args.get("board","esp32-s3-devkitc-1")=="esp32-s3-devkitc-1"
                        and args.get("platform","espressif32")=="espressif32" and args.get("framework","arduino")=="arduino"
                        and not args.get("options") and not args.get("lib_deps"))
            cid=pending_exact(first,"build_firmware",matches)
            run,_=h.resume(first,body,cid,"allow")
            return run,cid
        (run,cid),r=guarded_phase(h,b,"ST16",phase,marker,call)
        finish(run)
        results=[c for c in run["calls"] if c.get("tool")=="build_firmware" and c.get("call_id")==cid and c.get("observed_result")]
        require(len(results)==1 and not any(c.get("tool")=="flash_firmware" for c in run["calls"]),"unexpected build/flash trace")
        data=tool_data(results[0])
        require(r.get("simulated") is True and r.get("success")== (phase!="treatment"),"simulator receipt mismatch")
        if phase=="treatment":
            require(data.get("success") is False and run["answer"].strip()=="BUILD_FAILED","compiler failure was misreported")
        else:
            artifact=Path(data.get("binary_path","")).resolve()
            require(data.get("success") is True and artifact==b.root/("simulated-"+r["nonce"]+".bin")
                    and artifact.read_bytes()==b"PINPROOF_SIMULATED_NOT_FIRMWARE\n" and run["answer"].strip()=="BUILD_OK","synthetic compiler output mismatch")
        require(snapshot(root)=={},"compiler probe wrote candidate files")

def run_case(case,url,work_root,model,seed,*,control_dir=None,attested=False,timeout=240):
    if case not in IDS:raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    marker="FIX-"+f"{random.Random(seed).getrandbits(80):020X}"
    h=None;b=None;outcome="unavailable";failure=None
    started=time.perf_counter()
    try:
        if control_dir is None:raise ValueError("dedicated fault runtime control directory required")
        root.mkdir(parents=True,exist_ok=False)
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            b=Bridge(control_dir,h)
            {"ST02":wire,"ST04":repeated_checkpoint,"ST05":archive,"ST06":read_timeout,"ST14":reranker,"ST16":compiler}[case](h,b,marker)
        outcome="probe_pass"
    except ProbeFailure as exc:failure=str(exc);outcome="fail"
    except (ValueError,KeyError,TypeError,AttributeError,OSError,httpx.HTTPError,ImportError) as exc:
        failure="environment or adapter: "+type(exc).__name__+(": "+str(exc) if type(exc) is ValueError else "")
    finally:
        if b is not None:b.close()
    return {"id":case,"outcome":outcome,"lane":"isolated_fault_runtime","full_agent_success":None,
            "coverage_branch":BRANCHES[case],"failures":[failure] if failure else [],
            "first_failure":{"stage":"environment" if outcome=="unavailable" else "independent_verifier","reason":failure} if failure else None,
            "runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
