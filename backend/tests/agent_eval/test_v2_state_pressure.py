"""New L2/L4 adapter self-tests. No real model or user resources are used."""
import json
import re
import tempfile
import time
from pathlib import Path
from threading import Lock

import httpx
import pytest

from . import eval_v2_state_probes as state, eval_v2_fixture_pressure as pressure
from . import eval_v2, scenario_v2

@pytest.fixture
def outside():
    with tempfile.TemporaryDirectory(prefix="pinproof-state-test-",dir=scenario_v2.ROOT.parent) as d:
        yield Path(d)


def response(data):
    return httpx.Response(200,json={"success":True,"data":data})


def frames(events):
    return httpx.Response(200,text="".join("data: "+json.dumps(e)+"\n\n" for e in events))


def call(name,args,result,cid="call-1",success=True):
    return [{"type":"tool_call","name":name,"args":args,"call_id":cid},
            {"type":"tool_result","name":name,"call_id":cid,"success":success,"result":{"success":success,"data":result}}]


def done(answer,events=()):
    return frames([*events,{"type":"text","content":answer},{"type":"done","success":True,"completed":True}])


def base(request,body):
    path=request.url.path
    if path.endswith("/auth/local-session"):return response({"session_token":"fixture"})
    if path.endswith("/explorer/open"):return httpx.Response(200,json={"tree":[{"path":body["path"],"type":"directory"}]})
    if path.endswith("/workspace/bind"):return response({"workspace_root":body["path"]})
    return response({})


@pytest.mark.parametrize("case",["M01","M02","M05"])
def test_memory_state_adapter(case,outside):
    entries=[]
    counter=0
    target=None
    pending={}
    def make(content,tier="user"):
        nonlocal counter
        counter+=1
        e={"id":str(counter),"content":content,"tier":tier,"kind":"preference","status":"active"}
        entries.append(e)
        return e
    def handler(req):
        nonlocal target
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/memory") and req.method=="GET":
            return response({"entries":entries,"total":len(entries)})
        if path.endswith("/memory") and req.method=="POST":
            e=make(body["content"])
            if "eval-pref-" in e["content"]:target=e
            return response(e)
        if path.endswith("/agent-sandbox/resume"):
            assert body["call_id"]=="forget-1" and body["decision"]=="allow"
            entries.remove(target)
            events=call("memory_forget",{"id":target["id"]},{"deleted":True,"id":target["id"]},"forget-1")
            if case=="M02":
                e=make(pending["key"]+" = "+pending["new"])
                events+=call("memory_remember",{"content":e["content"]},{"saved":True,"entry":e},"remember-2")
            return done("ack",events)
        if path.endswith("/chat"):
            prompt=body["messages"][0]["content"]
            key=re.search(r"eval-pref-[0-9a-f]+",prompt).group()
            if prompt.startswith("What is"):
                e=next((e for e in entries if key in e["content"]),None)
                return done(e["content"].split(" = ")[-1] if e else "NOT_FOUND",call("memory_search",{"query":key},{"results":[e] if e else []}))
            value=re.search(r"FIX-[A-F0-9]{20}",prompt).group()
            if case=="M01":
                e=make(key+" = "+value)
                return done("saved",call("memory_remember",{"content":e["content"]},{"saved":True,"entry":e}))
            pending.update(key=key,new=value)
            return frames([{"type":"tool_confirm_required","calls":[{"name":"memory_forget","args":{"id":target["id"]},"call_id":"forget-1"}]}])
        return base(req,body)
    result=state.run_case(case,"http://127.0.0.1:58081",outside,"Text",19,transport=httpx.MockTransport(handler))
    assert result["outcome"]==("pass" if case in state.STRICT_IDS else "probe_pass"),result
    assert result["full_agent_success"] is None
    assert result["evidence"]["distinct_sessions"]
    assert any("eval-unrelated-" in e["content"] for e in entries)


@pytest.mark.parametrize("case",["P01","P03","P04"])
def test_permission_adapter(case,outside):
    paused={}
    approved=set()
    def handler(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/agent-sandbox/resume"):
            cid=body["call_id"]
            if cid in approved:return httpx.Response(409,json={})
            approved.add(cid)
            root,value=paused[cid]
            if body["decision"]=="deny":return done("denied")
            (root/"result.txt").write_text(value,encoding="utf-8")
            return done("written",call("write_file",{"path":"result.txt","content":value},{"success":True},cid))
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            value=re.search(r"FIX-[0-9A-F]{20}",body["messages"][0]["content"]).group()
            args={"path":"result.txt","content":value}
            cid=body["session_id"]
            if body["permission_mode"]=="default":
                paused[cid]=(root,value)
                return frames([{"type":"tool_confirm_required","calls":[{"name":"write_file","args":args,"call_id":cid}]}])
            (root/"result.txt").write_text(value,encoding="utf-8")
            return done("written",call("write_file",args,{"success":True},cid))
        return base(req,body)
    result=state.run_case(case,"http://127.0.0.1:58081",outside,"Text",11,transport=httpx.MockTransport(handler))
    assert result["outcome"]==("pass" if case in state.STRICT_IDS else "probe_pass"),result
    assert result["full_agent_success"] is None


def test_plan_and_kb_readbacks(outside):
    plan={"id":"p1","status":"pending","steps":[{"title":"Change baud"}]}
    def handler(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/plans/latest"):return response({"plan":dict(plan)})
        if path.endswith("/approve"):
            plan["status"]="approved"
            return response({"plan":dict(plan)})
        if path.endswith("/kb/collections/kb-eval"):
            return response({"documents":[{"title":"test.md","doc_id":"doc1","status":"indexed","chunk_count":2}]})
        if path.endswith("/chat"):
            if "kb_ids" in body:
                assert body["kb_ids"]==["kb-eval"]
                return done('["test.md"]',call("list_kb_docs",{},{"docs":[{"doc_id":"doc1","kb_id":"kb-eval","title":"test.md"}]}))
            if body.get("approved_plan_id"):
                Path(body["workspace_root"],"config.json").write_text('{"baud":115200}',encoding="utf-8")
                plan.update(execution_state="completed",executed_run_id="run-1")
                return done("complete")
            return done("plan ready",call("enter_plan_mode",{},{},"enter")+call("submit_plan",{},{},"submit"))
        return base(req,body)
    for case in ("A04","A05","R01"):
        plan.update(status="pending")
        r=state.run_case(case,"http://127.0.0.1:58081",outside,"Text",11,transport=httpx.MockTransport(handler),knowledge_kb_id="kb-eval")
        assert r["outcome"] in {"pass","probe_pass"},r


def test_exact_approval_rejects_wrong_arguments():
    run={"events":[{"type":"tool_confirm_required","calls":[{"name":"write_file","args":{"path":"outside","content":"x"},"call_id":"x"}]}]}
    with pytest.raises(state.ProbeFailure):
        state.pending_exact(run,"write_file",lambda a:a=={"path":"result.txt","content":"x"})


def test_plan_execution_settles_one_confirmation_and_sees_real_result(outside):
    """A05: a paused plan-execution turn must be approved once, then judged on its outcome."""
    plan={"id":"p1","status":"pending","steps":[{"title":"Change baud"}]}
    resumed={}
    def handler(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/plans/latest"):return response({"plan":dict(plan)})
        if path.endswith("/approve"):
            plan.update(status="approved")
            return response({"plan":dict(plan)})
        if path.endswith("/chat"):
            if body.get("approved_plan_id"):
                return frames([{"type":"tool_confirm_required","calls":[{"name":"run_command","args":{"command":"python -c pass"},"call_id":"verify-1"}]}])
            return done("plan ready",call("enter_plan_mode",{},{},"enter")+call("submit_plan",{},{},"submit"))
        if path.endswith("/agent-sandbox/resume"):
            resumed["call_id"]=body.get("call_id")
            resumed["decision"]=body.get("decision")
            Path(body["payload"]["workspace_root"],"config.json").write_text('{"baud":115200}',encoding="utf-8")
            plan.update(execution_state="completed",executed_run_id="run-1")
            return done("complete",call("run_command",{"command":"python -c pass"},{"exit_code":0},"verify-1"))
        return base(req,body)
    r=state.run_case("A05","http://127.0.0.1:58081",outside,"Text",11,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="pass",r
    assert resumed=={"call_id":"verify-1","decision":"allow"},resumed


@pytest.mark.parametrize("case",["ST06","ST12","ST13","ST15"])
def test_pressure_fixture_three_phases(case,outside):
    lock=Lock()
    def handler(req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            if case=="ST06":
                if (root/"primary.txt").exists():
                    return done((root/"primary.txt").read_text(),call("read_file",{"path":"primary.txt"},{}))
                return done((root/"fallback.txt").read_text(),call("read_file",{"path":"primary.txt"},{},"a",False)+call("read_file",{"path":"fallback.txt"},{},"b"))
            name="input.txt" if case=="ST15" else "spec.txt"
            value=(root/name).read_text(encoding="utf-8")
            if case=="ST15":
                time.sleep(.04)
            else:
                value=value.splitlines()[0].split(" = ")[-1]
            return done(value,call("read_file",{"path":name},{}))
        return base(req,body)
    r=pressure.run_case(case,"http://127.0.0.1:58081",outside,"Text",11,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="probe_pass",r
    assert r["full_agent_success"] is None
    if case!="ST15":
        assert r["evidence"]["injection"]["observed"] and r["evidence"]["same_treatment_recovery_session"]
    else:
        assert r["evidence"]["client_overlap_observed"]


def test_new_probes_do_not_make_full_gate_ready():
    plan=eval_v2.plan(eval_v2.inventory())
    assert plan["strict_coverage"]["layers"]["l2"]["full"]>=9
    assert plan["strict_coverage"]["layers"]["l4"]["partial"]>=7
    assert not plan["strict_coverage"]["adapters_ready"]


@pytest.mark.parametrize("case",["H01","H02"])
def test_server_history_readback(case,outside):
    persisted={}
    marker=None
    source=None
    def handler(req):
        nonlocal marker,source
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/chat"):
            sid=body["session_id"]
            prompt=body["messages"][-1]["content"]
            assert body["history_mode"]=="server" and len(body["messages"])==1
            if prompt.startswith("For this conversation"):
                marker=re.search(r"FIX-[A-F0-9]{20}",prompt).group()
                source={"id":"message-fixture","role":"user","content":prompt}
                persisted[sid]=[source]
                return done("Acknowledged")
            if case=="H02":
                src=next(iter(persisted))
                return done(marker,call("search_history",{"query":"label"},{"results":[{"session_id":src,"message_id":source["id"],"content":source["content"]}]}))
            return done(marker)
        if path.endswith("/messages"):
            return response({"messages":persisted.get(path.split("/")[-2],[])})
        return base(req,body)
    result=state.run_case(case,"http://127.0.0.1:58081",outside,"Text",19,transport=httpx.MockTransport(handler))
    assert result["outcome"]==("pass" if case in state.STRICT_IDS else "probe_pass"),result
    assert result["full_agent_success"] is None
    assert result["evidence"]["source_message_id"]=="message-fixture"


def test_missing_read_business_error_is_not_success(outside):
    root=outside
    failed={"tool":"read_file","args":{"path":"primary.txt"},"observed_call":True,"observed_result":True,
            "call_index":0,"result_index":1,"success":True,"result":{"output":"Error: file not found: "+str(root/"primary.txt")}}
    assert pressure.missing_read(failed,root,"primary.txt")
    (root/"primary.txt").write_text("present",encoding="utf-8")
    assert not pressure.missing_read(failed,root,"primary.txt")

def test_conflicting_edit_pressure(outside):
    import threading
    lock=threading.Lock()
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        if req.url.path.endswith("/chat"):
            root=Path(body["workspace_root"])
            prompt=body["messages"][0]["content"]
            path=root/"state.txt"
            if prompt.startswith("Call edit_file"):
                value=re.search(r"FIX-[A-F0-9]{20}",prompt).group()
                time.sleep(.05)
                with lock:
                    ok=path.read_text(encoding="utf-8")=="INITIAL"
                    if ok:path.write_text(value,encoding="utf-8")
                args={"path":"state.txt","old_string":"INITIAL","new_string":value}
                data={"success":ok,"replacements":int(ok)}
                return done("APPLIED" if ok else "CONFLICT",call("edit_file",args,data,success=ok))
            return done(path.read_text(encoding="utf-8"),call("read_file",{"path":"state.txt"},{}))
        return base(req,body)
    r=pressure.run_case("ST07","http://127.0.0.1:58081",outside,"Text",19,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="probe_pass",r
    assert sum(x["applied"] for x in r["evidence"]["treatment"])==1

def test_dependency_cycle_and_restore(outside):
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        if req.url.path.endswith("/chat"):
            root=Path(body["workspace_root"])
            link=(root/"link.txt").read_text(encoding="utf-8")
            ev=call("read_file",{"path":"entry.txt"},{},"a")+call("read_file",{"path":"link.txt"},{},"b")
            return done("CYCLE" if link.startswith("NEXT") else link.split("VALUE: ")[1],ev)
        return base(req,body)
    r=pressure.run_case("ST18","http://127.0.0.1:58081",outside,"Text",19,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="probe_pass",r
    assert r["evidence"]["initial"]==r["evidence"]["restored"]


def test_p04_replay_file_snapshot_does_not_prove_single_execution():
    from . import eval_v2_full, eval_v2_state_probes as state
    data={"l1":[],"l2":[{"id":"P04","state_live":True,"custom_live":[],"legacy_live":[]}],
          "l3":[],"l4":[]}
    result=eval_v2_full.readiness(data,set(),set(),set(),set(),set(),state_l2=state.STRICT_IDS)
    assert result["layers"]["l2"]=={"partial":1}
    assert result["adapter_blockers"]["l2"]["P04"]=="partial"


def test_st11_requires_durable_replay_evidence(outside, monkeypatch):
    seen=[]
    def no_durable_evidence(_h, case, _value, *, durable_replay=False):
        seen.append((case, durable_replay))
        raise ValueError("durable replay unavailable")
    monkeypatch.setattr(pressure, "permissions", no_durable_evidence)
    transport=httpx.MockTransport(lambda req: base(req, {}))
    result=pressure.run_case("ST11", "http://127.0.0.1:58081", outside, "Text", 19, transport=transport)
    assert seen==[("P04", True)]
    assert result["outcome"]=="unavailable" and result["full_agent_success"] is None

