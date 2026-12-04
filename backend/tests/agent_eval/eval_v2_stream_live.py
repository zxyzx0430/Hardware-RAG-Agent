"""ST10 live server-observed reconnect before and during/after the stream."""
from __future__ import annotations
import hashlib
import json
import random
import time
import uuid
from pathlib import Path

import httpx
from .eval_v2_live import guard,strict_terminal
from .eval_v2_state_probes import Harness,ProbeFailure,require
from .eval_v2_server_fault_probes import Bridge
from .eval_v2_stream_runtime import ALL_BOUNDARIES,matches
from .golden_live import _collect,stream_evidence_error
from .capability_v2 import snapshot


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()


def frames(response,rid,after=0,boundary=None):
    response.raise_for_status()
    if not response.headers.get("content-type","").startswith("text/event-stream"):
        raise ValueError("expected SSE")
    rows=[];lines=[];cursor=after
    for line in response.iter_lines():
        if line:
            lines.append(line);continue
        ids=[x[3:].strip() for x in lines if x.startswith("id:")]
        data=[x[5:].lstrip() for x in lines if x.startswith("data:")]
        frame_hash=hashlib.sha256("\n".join(lines).encode()).hexdigest()
        lines=[]
        if not data:continue
        event=json.loads("\n".join(data))
        require(isinstance(event,dict),"invalid SSE event")
        if event.get("type")=="heartbeat" and "seq" not in event:continue
        cursor+=1
        require(ids==[f"{rid}:{cursor}"] and type(event.get("seq")) is int and event.get("seq")==cursor
                and event.get("run_id")==rid,"missing, duplicated or foreign event")
        rows.append({"event":event,"frame_sha256":frame_hash,"observed_ms":time.monotonic_ns()/1e6})
        if boundary and matches(event,boundary):return rows
        if event.get("type")=="done":
            if boundary:raise ProbeFailure("stream ended before selected boundary")
            return rows
    raise ProbeFailure("stream ended without required boundary")


def chat(h,body,boundary=None,nonce=None):
    headers=dict(h.headers)
    if nonce:headers["X-PinProof-Eval-Nonce"]=nonce
    with h.client.stream("POST",h.url+"/chat",json=body,headers=headers) as response:
        response.raise_for_status()
        rid=response.headers.get("X-Run-Id")
        if not rid or "/" in rid:raise ValueError("durable run ID missing")
        # Closing immediately after headers intentionally consumes no event.
        rows=[] if boundary=="before_event" else frames(response,rid,boundary=boundary)
    return rid,rows


def replay(h,rid,after):
    with h.client.stream("GET",h.url+"/runs/"+rid+"/events",
                         headers={**h.headers,"Last-Event-ID":f"{rid}:{after}"}) as response:
        return frames(response,rid,after)


def events(rows):
    return [r["event"] for r in rows]


def verified_run(rows,marker):
    ev=events(rows)
    err=stream_evidence_error(ev,0)
    require(not err,"invalid persisted stream: "+str(err))
    run=_collect(ev)
    require(strict_terminal(run) and run["answer"].strip()==marker and not run["calls"],
            "persisted answer, terminal or tool behavior mismatch")
    # No replay timestamps can masquerade as original provider latency.
    run["events"]=ev
    run["timing"]={}
    return run


def completed(h,rid,sid,seq):
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        response=h.client.get(h.url+"/runs/"+rid,headers=h.headers)
        response.raise_for_status()
        body=response.json()
        row=body["run"]
        require(body.get("success") is True and row["id"]==rid and row["session_id"]==sid,"run ownership mismatch")
        if row["status"]=="completed":
            require(type(row["last_event_seq"]) is int and row["last_event_seq"]==seq
                    and row["pending_approvals"]==[],"persisted completion cursor mismatch")
            return row
        if row["status"] in {"failed","cancelled","interrupted"}:
            raise ProbeFailure("unexpected run terminal: "+row["status"])
        time.sleep(.1)
    raise ValueError("persisted completion not observed")


def wait_receipt(b,nonce):
    deadline=time.monotonic()+12
    while time.monotonic()<deadline:
        try:return b.read(nonce,"ST10_DISCONNECT","treatment")
        except (ValueError,OSError):time.sleep(.1)
    raise ValueError("server disconnect receipt unavailable")


def branch(h,b,boundary,marker):
    ns,nr=h.session(boundary+"-normal")
    ts,tr=h.session(boundary+"-treatment")
    common={"messages":[{"role":"user","content":f"Return exactly {marker}. Do not use tools."}],
            "model":h.model,"use_agent":True,"permission_mode":"plan","history_mode":"client",
            "skills_mode":"off"}
    if h.provider:common["provider"]=h.provider
    normal={**common,"session_id":ns,"workspace_root":str(nr)}
    treatment={**common,"session_id":ts,"workspace_root":str(tr)}
    require(snapshot(nr)==snapshot(tr)=={} and ns!=ts,"initial state mismatch")
    start=time.monotonic_ns()
    rid,rows=chat(h,normal)
    normal_request_ms=(time.monotonic_ns()-start)/1e6
    nrun=verified_run(rows,marker)
    completed(h,rid,ns,rows[-1]["event"]["seq"])
    require(events(replay(h,rid,0))==events(rows),"normal persisted replay mismatch")
    normal_ms=(time.monotonic_ns()-start)/1e6
    nonce=b.arm("ST10_DISCONNECT","treatment",marker,boundary=boundary)
    start=time.monotonic_ns()
    try:
        tid,prefix=chat(h,treatment,boundary,nonce)
        close_ms=(time.monotonic_ns()-start)/1e6
        receipt=wait_receipt(b,nonce)
        last=prefix[-1] if prefix else None
        if boundary=="first_event" and last["event"].get("type")=="text":
            raise ValueError("no pre-text stream event available for first boundary")
        if receipt.get("observed") is not True:
            raise ValueError("ASGI transport did not observe an actual disconnect")
        sent_at=receipt.get("selected_monotonic_ns")
        observed_at=receipt.get("observed_monotonic_ns")
        expected_seq=0 if boundary=="before_event" else last["event"]["seq"]
        expected_type="response_start" if boundary=="before_event" else last["event"]["type"]
        expected_hash=None if boundary=="before_event" else last["frame_sha256"]
        require(receipt["kind"]=="http.disconnect" and receipt["selected"] is True
                and receipt.get("target")=="asgi_disconnect" and receipt.get("boundary")==boundary
                and receipt["run_id"]==tid and tid!=rid
                and type(receipt.get("event_seq")) is int and receipt["event_seq"]==expected_seq
                and receipt["event_type"]==expected_type
                and receipt["frame_sha256"]==expected_hash
                and type(sent_at) is int and sent_at>0 and type(observed_at) is int and observed_at>=sent_at,
                "disconnect not bound to selected stream frame")
    finally:b.disarm()
    started_replay=time.monotonic_ns()
    cursor=prefix[-1]["event"]["seq"] if prefix else 0
    if boundary=="done":
        tail=replay(h,tid,cursor-1)
        require(events(tail)==events(prefix[-1:]),"completed-tail replay mismatch")
        full=prefix
    else:
        tail=replay(h,tid,cursor)
        full=prefix+tail
    require(events(replay(h,tid,0))==events(full),"reconnected stream differs from persisted full ledger")
    completed(h,tid,ts,full[-1]["event"]["seq"])
    trun=verified_run(full,marker)
    ended=time.monotonic_ns()
    replay_ms=(ended-started_replay)/1e6
    treatment_total=(ended-start)/1e6
    require(snapshot(nr)==snapshot(tr)=={},"read-only stream task changed workspace")
    h.runs.extend([nrun,trun])
    return {"boundary":boundary,"normal_run_id":rid,"treatment_run_id":tid,
            "normal_session_id":ns,"treatment_recovery_session_id":ts,
            "request_comparison_sha256":digest(common),"fixture_hash":digest({}),
            "server_receipt":receipt,"normal_events":events(rows),
            "treatment_prefix":events(prefix),"recovery_tail":events(tail),
            "phase_ms":{"normal":normal_ms,"normal_request":normal_request_ms,"treatment_until_close":close_ms,"recovery":replay_ms,"treatment_total":treatment_total},
            "normal_usage":nrun.get("tokens"),"treatment_usage":trun.get("tokens"),
            "normal_passed":True,"recovered_passed":True}


def run_case(case,url,work_root,model,seed,*,attested=False,control_dir=None,timeout=240):
    if case!="ST10":raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/("ST10-"+uuid.uuid4().hex)
    marker="FIX-"+f"{random.Random(seed).getrandbits(80):020X}"
    h=None;b=None;outcome="unavailable";errors=[];started=time.perf_counter()
    try:
        if control_dir is None:raise ValueError("dedicated server disconnect observer required")
        root.mkdir()
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            b=Bridge(control_dir,h)
            for boundary in ALL_BOUNDARIES:
                h.evidence.setdefault("disconnect_branches",[]).append(branch(h,b,boundary,marker))
        outcome="probe_pass"
    except ProbeFailure as exc:outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:
        errors.append("environment or adapter: "+type(exc).__name__+(": "+str(exc) if type(exc) is ValueError else ""))
    finally:
        if b is not None:b.close()
    return {"id":case,"outcome":outcome,"lane":"isolated_server_disconnect",
            "full_agent_success":None,"failures":errors,"runs":h.runs if h else [],
            "evidence":h.evidence if h else {},"fixture_seed":seed,
            "wall_ms":round((time.perf_counter()-started)*1000,3),
            "missing_evidence":["actual provider configuration and cache-state equivalence",
                                "network outage outside the SSE connection",
                                "real model run; offline self-test is not a baseline"]}
