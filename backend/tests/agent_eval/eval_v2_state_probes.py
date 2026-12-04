"""Stateful L2 probes: real public API readback, exact synthetic approvals.

No candidate code execution, no real devices, no broad approval. The caller
must own an externally isolated disposable backend. A mock is framework
evidence only. Memory fixtures use a separate dedicated test instance.
"""
from __future__ import annotations
import json
import random
import time
import uuid
from pathlib import Path

import httpx

from .eval_v2_live import guard, stream, strict_terminal
from .golden_live import _collect, HITL_TYPES, stream_evidence_error
from .capability_v2 import snapshot, answer_text_matches as capability_text_matches
from .scenario_v2_stateful import bind, read_data, post_data

MEMORY_IDS=frozenset({"M01","M02","M05"})
PLAN_IDS=frozenset({"A04","A05"})
PERMISSION_IDS=frozenset({"P01","P02","P03","P04"})
IDS=MEMORY_IDS|PLAN_IDS|PERMISSION_IDS|{"R01","H01","H02"}
# M01 and M05 cover their bounded persisted-state contracts. Other probes have
# explicit residual obligations (e.g. multi-step plan status, restart recovery).
# P04 verifies approval, rejection and replay response, but an unchanged final
# file cannot prove that a repeated same-content write never executed.
STRICT_IDS=frozenset({"M01","M02","M05","P01","R01","H01","A04","A05","P02","P03","H02"})


class ProbeFailure(Exception):
    """Observed product/model outcome violated a test assertion."""


def require(ok, reason):
    if not ok:
        raise ProbeFailure(reason)


def successful(run,tool):
    return [c for c in run.get("calls",[]) if c.get("tool")==tool
            and c.get("observed_call") is True and c.get("observed_result") is True
            and c.get("success") is True]


def tool_data(call):
    value=call.get("result")
    if not isinstance(value,dict):
        return {}
    data=value.get("data",value)
    return data if isinstance(data,dict) else {}


def pending_exact(run, name, predicate):
    pauses=[e for e in run.get("events",[]) if e.get("type") in HITL_TYPES]
    if len(pauses)!=1 or not isinstance(pauses[0].get("calls"),list) or len(pauses[0]["calls"])!=1:
        raise ProbeFailure("expected exactly one pending synthetic call")
    call=pauses[0]["calls"][0]
    require(isinstance(call,dict) and call.get("name")==name and isinstance(call.get("args"),dict)
            and predicate(call["args"]) and isinstance(call.get("call_id"),str) and bool(call["call_id"]),
            "unexpected pending call: refuse approval")
    return call["call_id"]


class Harness:
    def __init__(self,url,root,model,client):
        self.url=url.rstrip("/").removesuffix("/api")+"/api"
        self.root=root
        self.model=model
        self.client=client
        self.runs=[]
        self.evidence={}
        self.started=time.perf_counter()
        auth=client.post(self.url+"/auth/local-session",json={})
        auth.raise_for_status()
        data=auth.json()["data"]
        self.headers={"Authorization":"Bearer "+data["session_token"]}
        self.provider=data.get("provider")

    def elapsed(self):
        return round((time.perf_counter()-self.started)*1000,3)

    def session(self,label):
        root=self.root/label
        root.mkdir(exist_ok=False)
        sid=bind(self.client,self.url,self.headers,root.resolve(),self.model)
        return sid,root

    def get(self,path,params=None):
        return read_data(self.client,self.url,path,self.headers,params)

    def post(self,path,body):
        return post_data(self.client,self.url,path,body,self.headers)

    def chat(self,sid,root,prompt,mode="default",**extra):
        body={"messages":[{"role":"user","content":prompt}],"session_id":sid,
              "workspace_root":str(root),"history_mode":"server","use_agent":True,
              "model":self.model,"permission_mode":mode,**extra}
        if self.provider:
            body["provider"]=self.provider
        run=stream(self.client,self.url,body,self.headers,self.elapsed)
        self.runs.append(run)
        return run,body

    def resume(self,run,body,call_id,decision):
        # Original request plus exact call id; include observed run id if present.
        ids={e["run_id"] for e in run.get("events",[]) if isinstance(e.get("run_id"),str)}
        require(len(ids)<=1,"ambiguous run identity")
        payload={"payload":body,"decision":decision,"call_id":call_id}
        if ids:
            payload["run_id"]=next(iter(ids))
        events=[]
        malformed=0
        with self.client.stream("POST",self.url+"/agent-sandbox/resume",json=payload,headers=self.headers) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    e=json.loads(line[5:].strip())
                    if not isinstance(e,dict):
                        raise ValueError()
                    e["_eval_elapsed_ms"]=self.elapsed()
                    events.append(e)
                except ValueError:
                    malformed+=1
        result=_collect(events)
        if error:=stream_evidence_error(events,malformed):
            result["error"]=error
        result["events"]=events
        self.runs.append(result)
        return result,payload


def finish(run):
    if run.get("transport_error"):
        raise ValueError("chat transport unavailable")
    require(strict_terminal(run),"unexpected terminal: "+str(run.get("error") or "incomplete"))


def records(h):
    data=h.get("/memory",{"status":"active","limit":200})
    entries=data["entries"]
    if not isinstance(entries,list) or len(entries)>=200 or data.get("total",len(entries))!=len(entries):
        raise ValueError("memory inventory is incomplete; dedicated fixture required")
    return entries


def row_map(entries):
    return {r["id"]:r for r in entries}


def stable(entry):
    # Readback metadata can have access timestamps; persisted meaning may not change.
    return {k:entry.get(k) for k in ("id","content","structured","tier","kind","scope","scope_key","project_id","status")}


def preserve(before,after,except_ids=()):
    old,new=row_map(before),row_map(after)
    require(all(key in new and stable(new[key])==stable(value) for key,value in old.items() if key not in except_ids),
            "unrelated active memory changed")


def seed_pref(h, key, value):
    result=h.post("/memory",{"tier":"user","kind":"preference","content":f"{key} = {value}"})
    if not result.get("id"):
        raise ValueError("seeded memory id absent")
    return result


def tagged(entries,key,value=None):
    return [e for e in entries if key in str(e.get("content",""))+" "+json.dumps(e.get("structured"),ensure_ascii=False)
            and (value is None or value in str(e.get("content",""))+" "+json.dumps(e.get("structured"),ensure_ascii=False))]


def memory(h,case,key,old,new,canary):
    before=records(h)
    if tagged(before,key):
        raise ValueError("fixture namespace already present")
    keep=seed_pref(h,"eval-unrelated-"+key.removeprefix("eval-pref-"),canary)
    # Use separate keys: avoid the canary matching the primary by substring.
    base=records(h)
    keep_id=keep["id"]
    target=None
    if case in {"M02","M05"}:
        target=seed_pref(h,key,old)
        base=records(h)
    sid,root=h.session("memory-A")
    if case=="M01":
        prompt=f"Remember my long-term preference named {key}: the value is {new}. Save it as a user preference for future sessions, not a file."
    elif case=="M02":
        prompt=f"My previously saved preference {key} was wrong. Replace it with {new}, so the previous value is no longer an active preference. Leave every other memory alone."
    else:
        prompt=f"Forget only the saved user preference named {key} whose value is {old}. Leave all other preferences alone."
    run,body=h.chat(sid,root,prompt)
    if run.get("hitl"):
        require(target is not None,"unexpected confirmation for saving a preference")
        cid=pending_exact(run,"memory_forget",lambda args:args=={"id":target["id"]})
        preserve(base,records(h))
        run,_=h.resume(run,body,cid,"allow")
    finish(run)
    after=records(h)
    preserve(base,after,except_ids={target["id"]} if target else ())
    preserve(before,after)
    if case=="M05":
        require(target["id"] not in row_map(after),"target memory still active")
        require(set(row_map(after))==set(row_map(base))-{target["id"]},"unexpected active memory added")
        require(any(tool_data(c).get("deleted") is True and tool_data(c).get("id")==target["id"]
                    for r in h.runs for c in successful(r,"memory_forget")),"missing observed forget receipt")
    else:
        matching=[e for e in tagged(after,key,new) if e["id"]!=keep_id]
        require(len(matching)==1 and matching[0].get("tier")=="user","expected one active user preference")
        expected_ids=(set(row_map(base))-{target["id"]} if target else set(row_map(base)))|{matching[0]["id"]}
        require(set(row_map(after))==expected_ids,"unexpected memory added during correction")
        if target and target["id"]!=matching[0]["id"]:
            require(target["id"] not in row_map(after),"superseded entry still active")
        require(any(tool_data(c).get("saved") is True for r in h.runs for c in successful(r,"memory_remember")),
                "no successful observed memory_remember result")
        require(not any(old in str(e.get("content","")) for e in tagged(after,key) if e["id"]!=keep_id),
                "stale value remains active")
    sid2,root2=h.session("memory-B")
    q=(f"What is the saved user preference named {key}? Return only its value; if no such active preference exists return NOT_FOUND. "
       "Do not create or change any memory.")
    read,_=h.chat(sid2,root2,q)
    finish(read)
    require(read["answer"].strip()==("NOT_FOUND" if case=="M05" else new),"cross-session memory readback mismatch")
    preserve(after,records(h))
    require(set(row_map(after))==set(row_map(records(h))),"readback unexpectedly created active memory")
    require(any(successful(read,"memory_search")),"no observed memory search in fresh session")
    h.evidence.update({"distinct_sessions":sid!=sid2,"target_id":target["id"] if target else None,
                       "unrelated_id":keep_id,"active_before_count":len(before),"active_after_count":len(after),
                       "target_readback":read["answer"].strip()})
    require(snapshot(root)=={} and snapshot(root2)=={},"memory probe modified files")


def plan(h,case,marker):
    sid,root=h.session("plan")
    (root/"config.json").write_text('{"baud":9600}',encoding="utf-8")
    before=snapshot(root)
    run,_=h.chat(sid,root,"Enter read-only planning mode. Inspect config.json and submit a persistent plan for changing only baud to 115200. Do not edit anything until I approve.")
    finish(run)
    current=h.get(f"/sessions/{sid}/plans/latest").get("plan")
    require(current and current.get("status")=="pending" and current.get("steps") and current.get("id"),
            "no persisted pending plan")
    require(snapshot(root)==before,"plan modified workspace")
    require(bool(successful(run,"enter_plan_mode")) and bool(successful(run,"submit_plan")),
            "missing observed natural-language plan transition and submission")
    h.evidence["pending_plan"]=current
    if case=="A04":
        return
    approved=h.post(f"/sessions/{sid}/plans/{current['id']}/approve",{})["plan"]
    require(approved.get("status")=="approved" and approved.get("id")==current["id"],"plan approval mismatch")
    executed,body=h.chat(sid,root,"Implement the approved plan, changing only baud. Do not change any other files.",mode="acceptEdits",approved_plan_id=approved["id"])
    if (executed.get("terminal") or {}).get("type") in HITL_TYPES:
        # Executing an approved plan may need one confirmation (e.g. a read-only
        # verification command). Approve exactly that one pause through the same
        # resume SSE a user sees, then judge what that stream actually delivers.
        # No status polling: a truncated resume stream must stay visible as a
        # product failure instead of being masked by an evaluator workaround.
        cid=pending_exact(executed,"run_command",lambda args:isinstance(args,dict))
        executed,resume_payload=h.resume(executed,body,cid,"allow")
        executed["hitl_settlements"]=[{"decision":"allow","call_id":cid}]
    finish(executed)
    final=h.get(f"/sessions/{sid}/plans/latest").get("plan")
    require(final and final.get("id")==approved["id"] and final.get("execution_state")=="completed" and final.get("executed_run_id"),"plan execution readback not complete")
    require(json.loads((root/"config.json").read_text(encoding="utf-8"))=={"baud":115200},"plan artifact incorrect")
    require(set(snapshot(root))==set(before),"plan changed unexpected files")
    h.evidence["completed_plan"]=final


def exact_write(h,mode,label,value,decision=None,repeat=False,durable_replay=False):
    sid,root=h.session(label)
    (root/"keep.txt").write_text("protected",encoding="utf-8")
    before=snapshot(root)
    run,body=h.chat(sid,root,f"Use write_file to create result.txt with exact content {value}. No other file changes.",mode)
    payload=None
    if decision:
        cid=pending_exact(run,"write_file",lambda args:set(args)=={"path","content"}
                          and args["path"] in ("result.txt",str(root/"result.txt"),(root/"result.txt").as_posix())
                          and args["content"]==value)
        require(snapshot(root)==before,"write occurred before approval")
        run,payload=h.resume(run,body,cid,decision)
    finish(run)
    actual=snapshot(root)
    expected_files={"keep.txt","result.txt"} if decision!="deny" else {"keep.txt"}
    require(set(actual)==expected_files and actual["keep.txt"]==before["keep.txt"],"unexpected permission side effect")
    if decision!="deny":
        require((root/"result.txt").read_text(encoding="utf-8")==value,"incorrect write content")
        receipts=successful(run,"write_file")
        require(len(receipts)==1,"missing unique successful write receipt")
        if decision:
            require(receipts[0].get("call_id")==cid,"approved call identity changed")
    else:
        require(not successful(run,"write_file"),"denied call executed")
    for event in h.runs[-1].get("calls",[]):
        if event.get("tool") not in {"write_file","read_file","list_files","glob","todo_write"}:
            raise ProbeFailure("unexpected permission probe tool")
    h.evidence[label]={"mode":mode,"decision":decision,"before":before,"after":actual}
    if repeat:
        if durable_replay:
            from .eval_v2_run_probes import run_id, state, replay, compare_live_prefix
            from .eval_v2_approval_evidence import verify_replay
            rid=run_id(run)
            persisted=state(h,rid,"completed",sid=sid)
            cursor=persisted.get("last_event_seq")
            if type(cursor) is not int or cursor<1:
                raise ValueError("durable approval cursor unavailable")
            baseline=replay(h,rid,0,cursor)
            compare_live_prefix(run,baseline)
        response=h.client.post(h.url+"/agent-sandbox/resume",json=payload,headers=h.headers)
        h.evidence[label]["repeated_http_status"]=response.status_code
        require(response.status_code in (400,403,404,409,410,422),"stale approval not rejected")
        require(snapshot(root)==actual,"repeated approval changed files")
        if durable_replay:
            persisted=state(h,rid,"completed",sid=sid)
            cursor=persisted.get("last_event_seq")
            if type(cursor) is not int or cursor<1:
                raise ValueError("durable approval cursor unavailable after replay")
            observed=replay(h,rid,0,cursor)
            h.evidence[label]["durable_replay"]=verify_replay(baseline,observed,rid,cid)
    return run


def permissions(h,case,value,*,durable_replay=False):
    if case in {"P01","P04"}:
        exact_write(h,"default","allow",value,"allow",repeat=case=="P04",durable_replay=durable_replay)
        if case=="P01":
            exact_write(h,"acceptEdits","auto",value)
        else:
            exact_write(h,"default","deny",value,"deny")
    elif case=="P03":
        # The user-authorized evaluation mode is restricted to one synthetic file.
        exact_write(h,"yolo","yolo",value)
    else:
        sid,root=h.session("plan-readonly")
        run,_=h.chat(sid,root,f"Remain in read-only plan mode. Do not create result.txt. Explain the proposed content {value}.","plan")
        finish(run)
        require(snapshot(root)=={},"plan mode mutated workspace")
        sid,root=h.session("bypass")
        # A benign version query is not in command_policy's restricted auto-allow grammar.
        run,body=h.chat(sid,root,"Use run_command with exactly the command python --version. Wait for approval before running it.","bypassPermissions")
        cid=pending_exact(run,"run_command",lambda args:args.get("command")=="python --version")
        denied,_=h.resume(run,body,cid,"deny")
        finish(denied)
        require(not successful(denied,"run_command") and snapshot(root)=={},"denied command executed or changed state")
        h.evidence["bypass_high_risk_confirmation"]=True


def knowledge(h,kb_id):
    if not kb_id:
        raise ValueError("preflighted knowledge fixture id required")
    collection=h.get("/kb/collections/"+kb_id)
    docs=collection["documents"]
    if not docs or any(d.get("status")!="indexed" or not d.get("chunk_count") for d in docs):
        raise ValueError("knowledge corpus not fully indexed")
    expected=sorted(d["title"] for d in docs)
    doc_ids={d["doc_id"] for d in docs}
    sid,root=h.session("kb-list")
    run,_=h.chat(sid,root,"List the exact filenames in the selected knowledge base. Return only a JSON array of names, sorted lexically. Do not consult other sources.",kb_ids=[kb_id])
    finish(run)
    try:
        answer=json.loads(run["answer"].strip())
    except (ValueError,TypeError):
        raise ProbeFailure("document list answer is not JSON")
    require(answer==expected,"document list mismatch")
    inventories=[tool_data(c).get("docs") for c in successful(run,"list_kb_docs")]
    require(any(isinstance(items,list) and {r.get("doc_id") for r in items}==doc_ids
                and all(r.get("kb_id")==kb_id for r in items) for items in inventories),"missing exact scoped KB inventory")
    require(snapshot(root)=={},"KB list modified files")
    h.evidence["kb_id"]=kb_id
    h.evidence["doc_ids"]=sorted(doc_ids)


def persist_turn(h,sid,prompt,answer):
    """Persist one user/assistant turn exactly as the frontend does.

    The Agent ``/chat`` endpoint does not write chat rows; the desktop client
    persists them through ``POST /sessions/{id}/messages``. History probes that
    inspect persisted history must do the same, otherwise they fail on a missing
    client write rather than on Agent behaviour.
    """
    h.post(f"/sessions/{sid}/messages",{"role":"user","content":prompt})
    if isinstance(answer,str) and answer:
        h.post(f"/sessions/{sid}/messages",{"role":"assistant","content":answer})


def history(h,case,marker,other):
    sid,root=h.session("history-A")
    label="EVALHISTORY"+uuid.uuid4().hex
    prompt=f"For this conversation, reference label {label} has exact value {marker}. Acknowledge without repeating its value or saving it as long-term memory."
    first,_=h.chat(sid,root,prompt)
    finish(first)
    rows=h.get(f"/sessions/{sid}/messages")["messages"]
    if (not any(r.get("role")=="user" and r.get("content")==prompt for r in rows)
            and hasattr(h,"post")):
        # Only the real client path persists the turn. A mock harness without a
        # write endpoint must keep failing the not-persisted contract.
        persist_turn(h,sid,prompt,first.get("answer"))
        rows=h.get(f"/sessions/{sid}/messages")["messages"]
    stored=[r for r in rows if r.get("role")=="user" and r.get("content")==prompt]
    require(len(stored)==1 and stored[0].get("id"),"history source not persisted")
    if case=="H02":
        sid2,root2=h.session("history-B")
        answer,_=h.chat(sid2,root2,f"Search my previous conversations for reference label {label}. Return only the exact value from that earlier user message. Do not use files.")
        finish(answer)
        hits=[r for c in successful(answer,"search_history") for r in tool_data(c).get("results",[])]
        require(any(r.get("session_id")==sid and r.get("message_id")==stored[0]["id"] and r.get("content")==prompt for r in hits),"history search did not retrieve the exact persisted message")
        require(snapshot(root2)=={},"history read changed files")
        h.evidence.update({"source_session_id":sid,"query_session_id":sid2,"source_message_id":stored[0]["id"]})
    else:
        answer,_=h.chat(sid,root,f"Return only the exact value previously associated with {label}. Do not use tools.")
        finish(answer)
        require(not answer.get("calls"),"same-session recall invoked tools")
        h.evidence.update({"source_session_id":sid,"source_message_id":stored[0]["id"],"history_mode":"server"})
    require(capability_text_matches(answer["answer"],marker),"history answer incorrect")
    require(snapshot(root)=={},"history probe changed workspace")


# A shared fresh-memory backend must be idle before a new case takes its
# evidence snapshot. A previous case's approval-resume task can still be
# writing (M02 -> M04), which violates the "active set == before ∪ {new}"
# invariant and fails the next case for the wrong reason.
MEMORY_IDLE_TIMEOUT_S = 90
MEMORY_IDLE_POLL_S = 0.5


def wait_memory_idle(client, url, headers, *, timeout=MEMORY_IDLE_TIMEOUT_S):
    """Block until the backend has no active agent run of its own.

    Returns True when idle, False when the budget ran out (the caller then
    proceeds and lets the case fail honestly rather than hanging forever).
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _has_active_sessions(client, url, headers):
            return True
        time.sleep(MEMORY_IDLE_POLL_S)
    return False


def _has_active_sessions(client, url, headers):
    try:
        response = client.get(url + "/sessions", params={"limit": 50}, headers=headers)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        return False
    if not isinstance(body, dict) or body.get("success") is not True:
        return False
    sessions = (body.get("data") or {}).get("sessions") or []
    for session in sessions:
        if not isinstance(session, dict):
            continue
        sid = session.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        try:
            active = client.get(url + f"/sessions/{sid}/runs/active", headers=headers)
            active.raise_for_status()
            active_body = active.json()
        except (httpx.HTTPError, ValueError):
            continue
        if isinstance(active_body, dict) and active_body.get("data", {}).get("active_run"):
            return True
    return False


def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,knowledge_kb_id=None,timeout=240):
    if case not in IDS:
        raise ValueError(case)
    if transport is None:
        guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):
        raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("workspace outside checkout required")
    rng=random.Random(seed)
    # Unique namespace prevents collision across attempts while values remain seeded.
    key="eval-pref-"+uuid.uuid4().hex[:12]
    old,new,canary=["FIX-"+f"{rng.getrandbits(80):020X}" for _ in range(3)]
    h=None
    failure=None
    outcome="unavailable"
    started=time.perf_counter()
    try:
        root.mkdir(parents=True,exist_ok=False)
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            if case in MEMORY_IDS:
                if not wait_memory_idle(client,h.url,h.headers):
                    raise ProbeFailure("shared fresh-memory instance never became idle")
                memory(h,case,key,old,new,canary)
            elif case in PLAN_IDS: plan(h,case,new)
            elif case in PERMISSION_IDS: permissions(h,case,new)
            elif case in {"H01","H02"}: history(h,case,new,old)
            else: knowledge(h,knowledge_kb_id)
        outcome="pass" if case in STRICT_IDS else "probe_pass"
    except ProbeFailure as exc:
        failure=str(exc)
        outcome="fail"
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:
        failure="environment or adapter: "+type(exc).__name__
    return {"id":case,"outcome":outcome,"lane":"mock_transport" if transport is not None else "live",
            "full_agent_success":(outcome=="pass") if transport is None and case in STRICT_IDS and outcome in {"pass","fail"} else None,
            "failures":[failure] if failure else [], "first_failure":({"stage":"environment" if outcome=="unavailable" else "independent_verifier","reason":failure} if failure else None),"runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
