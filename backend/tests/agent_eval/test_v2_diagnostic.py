"""Diagnostic classification is independent of formal full-suite admission."""
from types import SimpleNamespace

from .eval_v2_diagnostic import classify, run_diagnostic


def fixtures():
    data = {"l1": [SimpleNamespace(id="one")], "l2": [{"id": "two"}],
            "l3": [{"id": "three"}], "l4": [{"id": "four"}]}
    ready = {"adapter_blockers": {"l1": {"one": "partial"}, "l2": {}, "l3": {}, "l4": {}}}
    return data, ready


def test_partial_adapter_and_probe_success_never_count_as_pass():
    data, ready = fixtures()
    base = {"input_sha256": "f", "input_unchanged": True}
    receipts = {"l1": {**base, "cases": [{"id": "one", "status": "pass"}]},
                "l2": {**base, "attempts": [{"id": "two", "attempt": 1,
                                              "outcome": "probe_pass", "full_agent_success": None}]}}
    report = classify(data, ready, receipts, 1, "f")
    assert report["formal_score"] is None
    assert report["cases"]["l1"][0]["status"] == "incomplete"
    assert report["cases"]["l2"][0]["status"] == "incomplete"
    assert report["cases"]["l3"][0]["status"] == "unavailable"


def test_missing_repeat_and_changed_inputs_cannot_pass():
    data, ready = fixtures()
    receipt = {"input_sha256": "f", "input_unchanged": True,
               "attempts": [{"id": "two", "attempt": 1, "outcome": "pass", "full_agent_success": True}]}
    assert classify(data, ready, {"l2": receipt}, 2, "f")["cases"]["l2"][0]["status"] == "incomplete"
    receipt["input_unchanged"] = False
    assert classify(data, ready, {"l2": receipt}, 1, "f")["cases"]["l2"][0]["status"] == "incomplete"
    receipt["input_unchanged"] = True
    assert classify(data, ready, {"l2": receipt}, 1, "f")["cases"]["l2"][0]["status"] == "pass"


def test_partial_adapter_observed_failure_is_not_hidden():
    data,ready=fixtures()
    receipt={"input_sha256":"f","input_unchanged":True,
             "cases":[{"id":"one","status":"fail"}]}
    result=classify(data,ready,{"l1":receipt},1,"f")
    assert result["cases"]["l1"][0]["status"]=="incomplete"
    assert result["observed_probe_failures"]==[{"layer":"l1","id":"one"}]


def test_diagnostic_uses_ledger_runner_to_verify_live_attempts():
    data, ready = fixtures()
    data["l1"] = [SimpleNamespace(id="one", runner="live")]
    ready["adapter_blockers"]["l1"] = {}
    receipt = {"input_sha256": "f", "input_unchanged": True, "cases": [
        {"id": "one", "runner": "pytest", "status": "pass", "attempts": [{"passed": True}]}
    ]}
    assert classify(data, ready, {"l1": receipt}, 2, "f")["cases"]["l1"][0]["status"] == "incomplete"


def test_blocked_environment_runs_only_offline_l1(tmp_path):
    data, ready = fixtures()
    calls = []
    def dispatch(argv):
        calls.append(argv[0])
        return 2
    options = {"l1": [], "l2": [], "l3": [], "l4": [], "repeats": 1}
    report = run_diagnostic(data, tmp_path, options, "f", ready, ["no isolated backend"], dispatch)
    assert calls == ["l1"]
    assert sum(len(rows) for rows in report["cases"].values()) == 4
    assert all(rows[0]["status"] == "unavailable" for rows in report["cases"].values())
def test_cli_diagnostic_does_not_pass_live_url_when_environment_is_blocked(tmp_path, monkeypatch):
    from . import eval_v2, eval_v2_diagnostic
    seen={}
    monkeypatch.setattr(eval_v2, "freeze_inputs", lambda _root: {"sha256":"frozen"})
    monkeypatch.setattr(eval_v2, "full_environment_errors", lambda _args: ["isolation unavailable"])
    def fake(data, scratch, options, fingerprint, readiness, blockers, dispatch):
        seen.update(options=options, blockers=blockers, fingerprint=fingerprint)
        return {"status":"diagnostic","formal_score":None,"counts":{}}
    monkeypatch.setattr(eval_v2_diagnostic, "run_diagnostic", fake)
    out=tmp_path/"diagnostic.json"
    code=eval_v2.main(["diagnostic","--scratch",str(tmp_path),"--out",str(out),
                       "--frozen-sha256","frozen","--url","http://127.0.0.1:58081"])
    assert code==2 and out.exists() and seen["blockers"]==["isolation unavailable"]
    assert all("--url" not in seen["options"][key] for key in ("l1","l2","l3","l4"))
