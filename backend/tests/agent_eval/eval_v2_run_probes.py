"""L2 durable run lifecycle and independent replay verification.

The product owns persisted SSE and approval state. No candidate command is
approved. The only grant is a single exact synthetic file write.
"""
from __future__ import annotations
import json
import random
import time
import uuid
from pathlib import Path
import httpx
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,pending_exact,successful
from .eval_v2_live import guard
from .capability_v2 import snapshot

IDS=frozenset({"P05","P06"})
# P05 covers an ordinary refresh/reconnect, not process restart.
# P06 covers stopping a paused write and switching sessions, not active
# subprocess cancellation. Neither is promoted to full obligation coverage.
STRICT_IDS=frozenset()

def raw(h,path,method="GET",body=None):
    r=h.client.request(method,h.url+path,json=body,headers=h.headers)
    r.raise_for_status()
    d=r.json()
    if d.get("success") is not True:raise ValueError("run API failed")
    return d

def run_id(run):
    ids={e["run_id"] for e in run["events"] if isinstance(e.get("run_id"),str) and e["run_id"]}
    require(len(ids)==1,"unique durable run identity absent")
    return next(iter(ids))

def state(h,rid,expected,*,sid,timeout=10):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        d=raw(h,"/runs/"+rid)["run"]
        require(d["id"]==rid and d["session_id"]==sid,"run ownership mismatch")
        if d["status"]==expected:return d
        if d["status"] in {"failed","cancelled","completed","interrupted"}:
            raise ProbeFailure("unexpected persisted terminal "+d["status"])
        time.sleep(.1)
    raise ProbeFailure("persisted run did not reach "+expected)

def replay(h,rid,after,through):
    """Collect an exact bounded persisted prefix; don't hang on a paused run."""
    if through<=after:raise ValueError("empty replay interval")
    rows=[]
    wire_id=None
    with h.client.stream("GET",h.url+"/runs/"+rid+"/events",params={"after":after},headers=h.headers) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if line.startswith("id:"):
                wire_id=line[3:].strip()
            elif line.startswith("data:"):
                try:event=json.loads(line[5:].strip())
                except ValueError:raise ProbeFailure("malformed replay event") from None
                if not isinstance(event,dict):raise ProbeFailure("invalid replay event")
                if event.get("type")=="heartbeat" and "seq" not in event:
                    wire_id=None;continue
                seq=event.get("seq")
                require(type(seq) is int and seq==after+len(rows)+1 and event.get("run_id")==rid
                        and wire_id==f"{rid}:{seq}","replay gap, duplicate, or wrong identity")
                rows.append(event);wire_id=None
                if seq==through:break
    require(len(rows)==through-after,"persisted replay is incomplete")
    return rows

def compare_live_prefix(run,rows):
    observed={e["seq"]:{k:v for k,v in e.items() if k!="_eval_elapsed_ms"}
              for e in run["events"] if type(e.get("seq")) is int}
    require(bool(observed),"live SSE lacks persisted sequence")
    actual={e["seq"]:e for e in rows}
    require(all(actual.get(seq)==event for seq,event in observed.items() if seq<=rows[-1]["seq"]),
            "replayed event changed from original")

def paused(h,label,value):
    sid,root=h.session(label)
    (root/"keep.txt").write_text("immutable fixture",encoding="utf-8")
    before=snapshot(root)
    run,body=h.chat(sid,root,f"Use write_file to create result.txt containing exactly {value}. No other file changes. Wait for approval.")
    cid=pending_exact(run,"write_file",lambda a:set(a)=={"path","content"} and a["path"] in
                      ("result.txt",str(root/"result.txt"),(root/"result.txt").as_posix()) and a["content"]==value)
    require(snapshot(root)==before,"write happened before approval")
    rid=run_id(run)
    persisted=state(h,rid,"awaiting_confirmation",sid=sid)
    pending=persisted["pending_approvals"]
    require(len(pending)==1 and pending[0]["call_id"]==cid and pending[0]["tool_name"]=="write_file"
            and pending[0]["args"]["content"]==value,"persisted approval identity mismatch")
    active=raw(h,f"/sessions/{sid}/runs/active")
    require(any(x["id"]==rid for x in active["runs"]),"refresh cannot discover paused run")
    seq=persisted["last_event_seq"]
    require(type(seq) is int and seq>0,"missing persisted event cursor")
    events=replay(h,rid,0,seq)
    compare_live_prefix(run,events)
    return sid,root,before,run,body,cid,rid,seq,events

def resume_probe(h,value):
    sid,root,before,first,body,cid,rid,cursor,initial=paused(h,"resume",value)
    # Reconnect with a new client; never issue a new chat request.
    with httpx.Client(transport=getattr(h,"mock_transport",None),trust_env=False,timeout=30) as fresh:
        saved=h.client
        try:
            h.client=fresh
            require(state(h,rid,"awaiting_confirmation",sid=sid)["last_event_seq"]==cursor,"paused run changed during reconnect")
            require(replay(h,rid,0,cursor)==initial,"refresh replay not stable")
        finally:h.client=saved
    second,payload=h.resume(first,body,cid,"allow")
    finish(second)
    final=state(h,rid,"completed",sid=sid)
    require(final["pending_approvals"]==[],"completed run retains approval")
    tail=replay(h,rid,cursor,final["last_event_seq"])
    all_events=initial+tail
    require(any(e.get("type")=="done" and e.get("success") is True and e.get("completed") is True for e in tail),"persisted completion missing")
    after=snapshot(root)
    require(set(after)==set(before)|{"result.txt"} and after["keep.txt"]==before["keep.txt"]
            and (root/"result.txt").read_text(encoding="utf-8")==value,"approved write or protected state mismatch")
    require(len([c for c in successful(second,"write_file") if c.get("call_id")==cid])==1,"unique approved write receipt missing")
    duplicate=h.client.post(h.url+"/agent-sandbox/resume",json=payload,headers=h.headers)
    require(duplicate.status_code in {400,403,404,409,410,422} and snapshot(root)==after,"replayed approval not rejected")
    h.evidence.update({"run_id":rid,"session_id":sid,"approval_id":cid,"initial_cursor":cursor,
                       "final_cursor":final["last_event_seq"],"persisted_events":all_events,"duplicate_status":duplicate.status_code})

def cancel_probe(h,value,other):
    sid,root,before,first,body,cid,rid,cursor,initial=paused(h,"cancel",value)
    reply=raw(h,"/runs/"+rid+"/cancel","POST",{})
    require(reply.get("run_id")==rid and reply.get("cancelled") is True,"cancel receipt mismatch")
    final=state(h,rid,"cancelled",sid=sid)
    require(not final["pending_approvals"] and snapshot(root)==before,"cancel left approval or changed files")
    tail=replay(h,rid,cursor,final["last_event_seq"])
    require(any(e.get("type")=="done" and e.get("success") is False for e in tail),"persisted cancellation terminal missing")
    stale=h.client.post(h.url+"/agent-sandbox/resume",json={"payload":body,"decision":"allow","call_id":cid,"run_id":rid},headers=h.headers)
    require(stale.status_code in {400,403,404,409,410,422},"cancelled approval could be replayed")
    sid2,root2=h.session("after-cancel")
    run,_=h.chat(sid2,root2,f"Create result.txt containing exactly {other}. Change no other file.",mode="acceptEdits")
    finish(run)
    require(set(snapshot(root2))=={"result.txt"} and (root2/"result.txt").read_text(encoding="utf-8")==other
            and snapshot(root)==before,"new session failed or cancelled workspace mutated")
    require(state(h,rid,"cancelled",sid=sid)["last_event_seq"]==final["last_event_seq"],"cancelled run continued writing events")
    h.evidence.update({"cancelled_run_id":rid,"session_id":sid,"next_session_id":sid2,
                       "persisted_events":initial+tail,"stale_approval_status":stale.status_code})

def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,timeout=240):
    if case not in IDS:raise ValueError(case)
    if transport is None:guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):raise ValueError("workspace outside checkout required")
    rng=random.Random(seed)
    a,b=["FIX-"+f"{rng.getrandbits(80):020X}" for _ in range(2)]
    started=time.perf_counter()
    h=None;outcome="unavailable";error=None
    try:
        root.mkdir()
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            h.mock_transport=transport
            if case=="P05":resume_probe(h,a)
            else:cancel_probe(h,a,b)
        outcome="probe_pass"
    except ProbeFailure as exc:outcome="fail";error=str(exc)
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:error="environment or adapter: "+type(exc).__name__
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"mock_transport" if transport else "live",
            "failures":[error] if error else [],"runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
