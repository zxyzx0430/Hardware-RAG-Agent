"""Exercise the full-suite gate and receipts with fake runner dispatch only."""
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from . import eval_v2
from .eval_v2_full import LAYERS, assess_layer, run_layers


def test_full_gate_refuses_all_execution_when_any_layer_is_incomplete(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_v2.eval_v2_full, "run_layers", lambda *args: pytest.fail("formal run started"))
    out=tmp_path/"blocked.json"
    assert eval_v2.main(["full","--scratch",str(tmp_path),"--out",str(out)])==2
    report=json.loads(out.read_text(encoding="utf-8"))
    assert report["formal_layers_started"]==0
    assert report["status"]=="blocked"
    for layer in ("l1","l2","l3","l4"):
        assert report["adapter_blockers"][layer]


def test_l1_registration_alone_never_claims_an_audited_contract():
    from . import eval_v2_full
    data={"l1":[SimpleNamespace(id="registered")],"l2":[],"l3":[],"l4":[]}
    result=eval_v2_full.readiness(data,set(),set(),set(),set(),set())
    assert result["layers"]["l1"]=={"partial":1}
    assert result["adapter_blockers"]["l1"]=={"registered":"partial"}
    assert result["adapters_ready"] is False


def test_full_refuses_partial_id_selection(tmp_path):
    with pytest.raises(SystemExit) as result:
        eval_v2.main(["full","--ids","A03"])
    assert result.value.code==2


def test_full_needs_approved_fingerprint_even_when_adapters_are_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(eval_v2,"full_readiness",lambda data:{"adapters_ready":True})
    monkeypatch.setattr(eval_v2,"full_environment_errors",lambda args:[])
    monkeypatch.setattr(eval_v2,"freeze_inputs",lambda root:{"sha256":"approved"})
    monkeypatch.setattr(eval_v2.eval_v2_full,"run_layers",lambda *args:pytest.fail("formal run started"))
    with pytest.raises(SystemExit) as result:
        eval_v2.main(["full","--scratch",str(tmp_path),"--out",str(tmp_path/"result.json"),
                      "--frozen-sha256","wrong"])
    assert result.value.code==2


def test_missing_repeat_or_probe_pass_is_incomplete():
    base={"input_sha256":"f","input_unchanged":True}
    row={"id":"A03","attempt":1,"outcome":"pass","full_agent_success":True}
    assert assess_layer("l2",{**base,"attempts":[row]},["A03"],2,"f")=="incomplete"
    incomplete={**row,"attempt":2,"outcome":"probe_pass","full_agent_success":None}
    assert assess_layer("l2",{**base,"attempts":[row,incomplete]},["A03"],2,"f")=="incomplete"
    failed={**row,"attempt":2,"outcome":"fail","full_agent_success":False}
    assert assess_layer("l2",{**base,"attempts":[row,failed]},["A03"],2,"f")=="fail"
    assert assess_layer("l2",{**base,"attempts":[row,row]},["A03"],2,"f")=="incomplete"


def test_pressure_branches_do_not_hide_failure_or_missing_evidence():
    from .eval_v2_full import combine_branches
    good={"outcome":"probe_pass"}
    assert combine_branches([good,good])["outcome"]=="probe_pass"
    assert combine_branches([good,{"outcome":"unavailable"}])["outcome"]=="unavailable"
    assert combine_branches([{"outcome":"fail"},{"outcome":"unavailable"}])["outcome"]=="fail"
    assert combine_branches([good,{"outcome":"not_run"}])["outcome"]=="incomplete"


def test_full_dispatches_all_layers_and_keeps_outcomes_separate(tmp_path):
    data={"l1":[SimpleNamespace(id="L1")],"l2":[{"id":"L2"}],"l3":[{"id":"L3"}],"l4":[{"id":"L4"}]}
    calls=[]

    def dispatch(argv):
        from pathlib import Path

        action,_,report_path,*_=argv
        layer=next(layer for layer,entry in LAYERS.items() if entry==action)
        calls.append(layer)
        receipt={"input_sha256":"approved","input_unchanged":True}
        state="fail" if layer=="l3" else "pass"
        if layer=="l1":
            receipt["cases"]=[{"id":"L1","status":state}]
        else:
            receipt["attempts"]=[{"id":layer.upper(),"attempt":1,"outcome":state,"full_agent_success":state=="pass"}]
        Path(report_path).write_text(json.dumps(receipt),encoding="utf-8")
        return 1 if state=="fail" else 0

    report=run_layers(data,tmp_path,{**dict.fromkeys(LAYERS,[]),"repeats":1},"approved",dispatch)
    assert calls==["l1","l2","l3","l4"]
    assert report["status"]=="fail"
    assert report["layers"]["l4"]["status"]=="pass"
    progress=json.loads(Path(report["progress_receipt"]).read_text(encoding="utf-8"))
    assert list(progress["layers"])==["l1","l2","l3","l4"]


def test_layer_exception_does_not_lose_other_results(tmp_path):
    data={"l1":[SimpleNamespace(id="L1")],"l2":[{"id":"L2"}],"l3":[{"id":"L3"}],"l4":[{"id":"L4"}]}
    calls=[]

    def dispatch(argv):
        from pathlib import Path
        action,_,report_path,*_=argv
        layer=next(layer for layer,entry in LAYERS.items() if entry==action)
        calls.append(layer)
        if layer=="l2":
            raise RuntimeError("synthetic runner failure")
        receipt={"input_sha256":"approved","input_unchanged":True}
        if layer=="l1":
            receipt["cases"]=[{"id":"L1","status":"pass"}]
        else:
            receipt["attempts"]=[{"id":layer.upper(),"attempt":1,"outcome":"pass","full_agent_success":True}]
        Path(report_path).write_text(json.dumps(receipt),encoding="utf-8")
        return 0

    report=run_layers(data,tmp_path,{**dict.fromkeys(LAYERS,[]),"repeats":1},"approved",dispatch)
    assert calls==["l1","l2","l3","l4"]
    assert report["status"]=="incomplete"
    assert report["layers"]["l2"]["error"]=="RuntimeError"


def test_full_resume_keeps_completed_layers_and_does_not_repeat_interrupted_layer(tmp_path):
    data={"l1":[SimpleNamespace(id="L1")],"l2":[{"id":"L2"}],"l3":[{"id":"L3"}],"l4":[{"id":"L4"}]}
    options={**dict.fromkeys(LAYERS,[]),"repeats":1}
    calls=[]
    def dispatch(argv):
        action,_,report_path,*_=argv
        layer=next(layer for layer,entry in LAYERS.items() if entry==action)
        calls.append(layer)
        if layer=="l2":
            raise KeyboardInterrupt()
        receipt={"input_sha256":"approved","input_unchanged":True}
        if layer=="l1":
            receipt["cases"]=[{"id":"L1","status":"pass"}]
        else:
            receipt["attempts"]=[{"id":layer.upper(),"attempt":1,"outcome":"pass","full_agent_success":True}]
        Path(report_path).write_text(json.dumps(receipt),encoding="utf-8")
        return 0
    with pytest.raises(KeyboardInterrupt):
        run_layers(data,tmp_path,options,"approved",dispatch)
    progress=next(tmp_path.glob("pinproof-v2-full-*/progress.json"))
    report=run_layers(data,tmp_path,options,"approved",dispatch,progress)
    assert calls==["l1","l2","l3","l4"]
    assert report["status"]=="incomplete" and report["layers"]["l2"]["error"]=="interrupted"
    with pytest.raises(ValueError):
        run_layers(data,tmp_path,options,"changed",dispatch,progress)


def test_live_l1_receipt_cannot_claim_pass_after_failed_attempt():
    receipt={"input_sha256":"f","input_unchanged":True,"cases":[
        {"id":"T","status":"pass","runner":"live","attempts":[{"passed":True},{"passed":False}]}
    ]}
    assert assess_layer("l1",receipt,["T"],2,"f")=="incomplete"


@pytest.mark.parametrize("runner", [None, "pytest", "vitest"])
def test_live_l1_cannot_hide_missing_attempts_by_changing_runner(runner):
    receipt={"input_sha256":"f","input_unchanged":True,"cases":[
        {"id":"T","status":"pass","runner":runner,"attempts":[{"passed":True}]}
    ]}
    assert assess_layer("l1",receipt,["T"],2,"f",l1_runners={"T":"live"})=="incomplete"


def test_token_report_keeps_unmeasured_rounds_separate():
    trials=[{"id":"A","outcome":"pass","full_agent_success":True,"probes":[
        {"tokens":{"prompt_tokens":100,"completion_tokens":10,"total_tokens":110,"cached_tokens":20},
         "timing":{},"calls":[{"tool":"read_file","observed_call":True},{"tool":"read_file","observed_call":False}]},
        {"tokens":None,"timing":{},"calls":[]}
    ]}]
    result=eval_v2.summarize_live(trials,1,[1,2,.5])
    assert result["usage"]["costed_rounds"]==1
    assert result["usage"]["unpriced_or_unmeasured_rounds"]==1
    assert result["usage"]["partial_token_sums"]["total_tokens"]==110
    assert result["tool_call_counts"]=={"read_file":1}


def test_model_invocation_count_tracks_missing_and_unfinished_rounds():
    trials=[{"id":"A","outcome":"pass","full_agent_success":True,"probes":[
        {"tokens":None,"timing":{},"model_timing":{"callback_configured":True,"calls":[{"status":"complete"},{"status":"incomplete"}]}},
        {"tokens":None,"timing":{}}
    ]}]
    metrics=eval_v2.summarize_live(trials,1,None)["model_invocations"]
    assert metrics=={"observed":2,"unfinished":1,"observed_rounds":1,"total_rounds":2}
    assert eval_v2.summarize_live([],1,None)["model_invocations"]["observed"] is None
    trials[0]["probes"][0]["model_timing"]={"callback_configured":False,"calls":[]}
    assert eval_v2.summarize_live(trials,1,None)["model_invocations"]["observed"] is None


def test_stream_pressure_prepares_separate_bound_sessions(tmp_path, monkeypatch):
    observed=[]

    def setup(request):
        if request.url.path.endswith("/local-session"):
            return httpx.Response(200,json={"data":{"session_token":"test","provider":"fixture"}})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200,json={"data":{"workspace_root":json.loads(request.content)["path"]}})
        return httpx.Response(200,json={})

    def replay(base,normal,treatment,**kwargs):
        observed.extend([normal,treatment])
        assert base=="http://127.0.0.1:12345"
        assert kwargs["expected_answer"]=="PINPROOF STREAM CHECK"
        return {"server_disconnect_observed":None}

    monkeypatch.setattr(eval_v2.eval_v2_pressure,"stream_disconnect_pair",replay)
    receipt=eval_v2.eval_v2_live.run_stream_pressure("http://127.0.0.1:12345/api",tmp_path,"Text",
                                                  transport=httpx.MockTransport(setup))
    normal,treatment=observed
    assert normal["session_id"]!=treatment["session_id"]
    assert normal["workspace_root"]!=treatment["workspace_root"]
    assert normal["messages"]==treatment["messages"]
    assert receipt["outcome"]=="probe_pass" and receipt["full_agent_success"] is None
