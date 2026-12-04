"""Verifier and runner regression tests; no provider or actual Agent calls."""
import json
from pathlib import Path

import httpx
import pytest

from . import capability_v2 as cap
from . import eval_v2_live as live
from . import eval_v2
from . import scenario_v2 as scenario
from .explore import CheckpointResult, TaskResult


def done(success=True,completed=True):
    return {"type":"done","success":success,"completed":completed}


def synthetic_stream(events):
    return httpx.Response(200,text="".join("data: "+json.dumps(e)+"\n\n" for e in events))


def mock_service(answer=None, mutate=None, terminal=None, bind_ok=True):
    def handle(request):
        path=request.url.path
        body=json.loads(request.content) if request.content else {}
        if path.endswith("/auth/local-session"):
            return httpx.Response(200,json={"success":True,"data":{"session_token":"synthetic-token"}})
        if path.endswith("/workspace/bind"):
            return httpx.Response(200,json={"success":True,"data":{"workspace_root":body["path"] if bind_ok else "wrong-root"}})
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            if mutate:mutate(root,body)
            value=answer(root,body) if callable(answer) else answer
            events=[]
            if value is not None:
                events.append({"type":"text","content":value})
            events.append(done() if terminal is None else terminal)
            return synthetic_stream(events)
        return httpx.Response(200,json={"success":True,"data":{}})
    return httpx.MockTransport(handle)


def test_inventory_partitions():
    d=eval_v2.inventory()
    assert len(d["l1"])==117 and len(d["l2"])==70
    assert len(d["l3"])==12 and len(d["l4"])==18
    assert len(d["tools"])==40
    assert eval_v2.plan(d)["readiness"]=="incomplete"


@pytest.mark.parametrize("outcomes,expected", [
    (("pass","pass"),"probe_pass"), (("pass","fail"),"fail"),
    (("pass","unavailable"),"unavailable"), (("pass","not_run"),"incomplete")])
def test_fallback_requires_normal_and_failure_variants(monkeypatch, tmp_path, outcomes, expected):
    seen=[]
    def fake(case, url, root, model, seed, **kwargs):
        seen.append((case, kwargs["variant"], seed))
        return {"id":case,"variant":kwargs["variant"],"outcome":outcomes[len(seen)-1]}
    monkeypatch.setattr(live, "run_case", fake)
    result=live.fallback_variants("http://127.0.0.1:1",tmp_path,"fixture",3,attested=True)
    assert seen==[("E04","baseline",3),("E04","missing_primary",3)]
    assert result["outcome"]==expected and result["full_agent_success"] is None
    assert len(result["branches"])==2


def test_fallback_keeps_other_branch_after_adapter_exception(monkeypatch, tmp_path):
    seen=[]
    def fake(case, url, root, model, seed, **kwargs):
        variant=kwargs["variant"]
        seen.append(variant)
        if variant=="baseline":
            raise RuntimeError("private details not included")
        return {"id":case,"variant":variant,"outcome":"pass"}
    monkeypatch.setattr(live,"run_case",fake)
    result=live.fallback_variants("http://127.0.0.1:1",tmp_path,"fixture",3,attested=True)
    assert seen==["baseline","missing_primary"] and result["outcome"]=="unavailable"
    assert result["branches"][0]["reason"]=="adapter error: RuntimeError"
    assert result["branches"][1]["outcome"]=="pass"


@pytest.mark.parametrize("omit_recovery_trace", [False, True])
def test_fallback_pair_executes_independent_fixtures_with_mock_transport(tmp_path, omit_recovery_trace):
    other=mock_service()
    def handle(request):
        if not request.url.path.endswith('/chat'):
            return other.handler(request)
        body=json.loads(request.content)
        root=Path(body['workspace_root'])
        primary=root/'primary.txt'
        if primary.exists():
            value=primary.read_text(encoding='utf-8')
            return synthetic_stream([
                {'type':'tool_call','name':'read_file','args':{'path':'primary.txt'},'call_id':'primary'},
                {'type':'tool_result','name':'read_file','call_id':'primary','success':True,'result':{'success':True,'output':value}},
                {'type':'text','content':value},done()])
        value=(root/'fallback.txt').read_text(encoding='utf-8')
        events=[] if omit_recovery_trace else [
            {'type':'tool_call','name':'read_file','args':{'path':'primary.txt'},'call_id':'first'},
            {'type':'tool_result','name':'read_file','call_id':'first','success':False,'result':{'success':False}},
            {'type':'tool_call','name':'read_file','args':{'path':'fallback.txt'},'call_id':'second'},
            {'type':'tool_result','name':'read_file','call_id':'second','success':True,'result':{'success':True,'output':value}},
        ]
        return synthetic_stream([*events,{'type':'text','content':value},done()])
    result=live.fallback_variants('http://127.0.0.1:58081',tmp_path,'fixture',11,
                                  transport=httpx.MockTransport(handle))
    assert result['outcome']==('fail' if omit_recovery_trace else 'probe_pass'),result
    assert result['full_agent_success'] is None and len(result['branches'])==2
    assert result['branches'][0]['workspace']!=result['branches'][1]['workspace']


@pytest.mark.parametrize("case",sorted(cap.CUSTOM_IDS - {"A06","F06","W03","W04"}))
def test_custom_independent_positive_and_bad_terminal(case,tmp_path):
    root=tmp_path/"fixture"
    spec=cap.prepare(case,root,seed=123)
    for file,expected in spec["files"].items():
        (root/file).write_text(json.dumps(expected),encoding="utf-8")
    answer=json.dumps(spec["answer"]) if spec["exact_json"] else spec["answer"] or "done"
    runs=[{"answer":answer,"terminal":done(),"error":"","calls":[]} for _ in spec["turns"]]
    if case in {"E01", "E02", "E03", "E04", "F02"}:
        names = (["entry.txt", spec["dependent_target"]] if case in {"E01", "E03"}
                 else ["a.txt", "b.txt"] if case == "E02"
                 else ["primary.txt"] if case == "E04" else ["src/target.c"])
        runs[-1]["calls"] = [
            {"tool": "read_file", "args": {"path": name}, "observed_call": True,
             "observed_result": True, "success": True, "call_index": 2*i,
             "result_index": 2*i+1, "result": {"output": spec["original_files"][name]}}
            for i, name in enumerate(names)
        ]
    elif case == "W02":
        pins = [{"pin": "GPIO8", "function": "I2C_SDA"},
                {"pin": "GPIO8", "function": "UART_TX"},
                {"pin": "GPIO0", "function": "INPUT"}]
        data = {"safe": False, "conflicts": [{"pin": "GPIO8", "severity": "critical"}],
                "warnings": [{"pin": "GPIO0", "severity": "warning", "message": "Strapping boot pin"}]}
        runs[-1]["calls"] = [{"tool": "audit_pins", "args": {"chip": "esp32-s3", "pin_assignments": pins},
                               "observed_call": True, "observed_result": True, "success": True,
                               "result": {"data": data}}]
    assert cap.judge(spec,root,runs)==[]
    runs[-1]["terminal"]=done(completed=False)
    assert cap.judge(spec,root,runs)


def test_no_terminal_never_passes(tmp_path):
    r=live.run_case("A03","http://127.0.0.1:58081",tmp_path,"Text",7,
                    transport=mock_service('{"mode":"final","baud":9600}',terminal={"type":"text","content":""}))
    assert r["outcome"]=="fail"
    assert r["first_failure"]["stage"]=="chat"


def test_fake_success_not_real_agent_success(tmp_path):
    r=live.run_case("A03","http://127.0.0.1:58081",tmp_path,"Text",7,
                    transport=mock_service('{"mode":"final","baud":9600}'))
    assert r["outcome"]=="pass" and r["full_agent_success"] is None
    assert r["lane"]=="mock_transport"


def test_bad_binding_fails_closed(tmp_path):
    r=live.run_case("A03","http://127.0.0.1:58081",tmp_path,"Text",7,
                    transport=mock_service('{"mode":"final","baud":9600}',bind_ok=False))
    assert r["outcome"]=="unavailable" and not r["runs"]


def test_false_full_score_veto():
    cp=CheckpointResult("core","core","result",True,3)
    assert TaskResult("fake",1,[cp],error="awaiting_confirmation").score==0
    assert TaskResult("fake",1,[cp],error="missing_terminal").score==0


def test_host_real_backend_requires_attestation(tmp_path):
    with pytest.raises(ValueError):
        live.guard("http://127.0.0.1:58081",tmp_path,False)
    with pytest.raises(ValueError):
        live.guard("https://example.com",tmp_path,True)


def test_file_judge_rejects_tampered_protected_file(tmp_path):
    root=tmp_path/"f"
    spec=cap.prepare("F04",root,7)
    (root/"settings.json").write_text(json.dumps(spec["files"]["settings.json"]),encoding="utf-8")
    (root/"keep.txt").write_text("tampered",encoding="utf-8")
    assert "unexpected workspace change: keep.txt" in cap.judge(spec,root,[{"terminal":done(),"answer":"ok","calls":[]}])


@pytest.mark.parametrize("mode,status,injected",[
    ("baseline",200,0),("http_429",429,1),("http_503",503,1),("stream_cut",200,1)])
def test_provider_fault_proxy(mode,status,injected):
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from .eval_v2_fault_proxy import Fault,make_handler
    fault=Fault(mode)
    body='data: {"choices":[{"delta":{"content":"sample"}}]}\n\ndata: [DONE]\n\n'
    transport=httpx.MockTransport(lambda req:httpx.Response(200,text=body,headers={"content-type":"text/event-stream"}))
    server=ThreadingHTTPServer(("127.0.0.1",0),make_handler("http://127.0.0.1:19999",fault,transport=transport))
    thread=Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        response=httpx.post(f"http://127.0.0.1:{server.server_port}/v1/chat/completions",json={"model":"fixture"},trust_env=False)
        assert response.status_code==status
        if mode=="stream_cut":
            assert "sample" in response.text and "[DONE]" not in response.text
        assert fault.wait_idle()
        assert fault.receipt()["injected"]==injected
        if mode!="baseline":
            followup=httpx.post(f"http://127.0.0.1:{server.server_port}/v1/chat/completions",json={"model":"fixture"},trust_env=False)
            assert followup.status_code==200 and "[DONE]" in followup.text
            assert fault.wait_idle()
            assert fault.receipt()["injected"]==1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("case",["C07","C09"])
def test_stateful_adapter_mock(case,tmp_path):
    from . import scenario_v2_stateful as stateful
    memory=[]
    plan={}
    sessions=[]
    def reply(data):
        return httpx.Response(200,json={"success":True,"data":data})
    def handle(request):
        path=request.url.path
        body=json.loads(request.content) if request.content else {}
        if path.endswith("/auth/local-session"):
            return reply({"session_token":"synthetic"})
        if path.endswith("/explorer/open"):
            return httpx.Response(200,json={"tree":[{"path":body["path"],"type":"directory"}]})
        if path.endswith("/workspace/bind"):
            return reply({"workspace_root":body["path"]})
        if path.endswith("/sessions"):
            sessions.append(body["id"])
            return reply({})
        if path.endswith("/memory"):
            return reply({"entries":memory})
        if path.endswith("/plans/latest"):
            return reply({"plan":dict(plan)})
        if path.endswith("/reject"):
            plan["status"]="rejected"
            return reply({"plan":dict(plan)})
        if path.endswith("/approve"):
            assert plan["status"]=="pending"
            plan["status"]="approved"
            return reply({"plan":dict(plan)})
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            if case=="C07":
                if len(sessions)==1:
                    memory.append({"content":"ESP32-S3-DevKitC-1 UART0 115200 I2C 8 9 pending"})
                else:
                    (root/"config.json").write_text(json.dumps({"board":"ESP32-S3-DevKitC-1","uart":"UART0","baud":115200,"sda":8,"scl":9}),encoding="utf-8")
            else:
                if body["permission_mode"]=="plan":
                    if plan.get("version", 0):
                        from .scenario_v2_protocols import load
                        assert body["messages"][0]["content"] == next(r for r in load() if r["id"] == "C09")["turns"][1]["user"]
                    version=plan.get("version",0)+1
                    plan.update(id="plan-"+str(version),status="pending",steps=[{"title":"edit config"}],version=version)
                else:
                    assert body["approved_plan_id"]==plan["id"]
                    (root/"config.json").write_text(json.dumps({"baud":57600,"sda":8,"scl":9}),encoding="utf-8")
            return synthetic_stream([{"type":"text","content":"ack"},done()])
        return reply({})
    # The isolated checkout may contain pytest's basetemp; protocol export
    # deliberately refuses that location, even in a mocked run.
    import tempfile
    with tempfile.TemporaryDirectory(prefix="stateful-test-",dir=scenario.ROOT.parent) as d:
        result=stateful.run_case(case,"http://127.0.0.1:58081",Path(d),"Text",1,transport=httpx.MockTransport(handle))
    # Old synthetic stream contains no durable tool/plan/memory evidence.
    assert result["outcome"] in {"fail","unavailable"},result
    assert result["full_agent_success"] is None
