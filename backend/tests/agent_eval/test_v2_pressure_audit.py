"""Mock-only checks of pressure evidence and provider proxy bookkeeping."""
import copy
import httpx
import pytest

from . import eval_v2_pressure as pressure, scenario_v2


def record(phase):
    context = {key: "fixed" for key in pressure.FAIR_FIELDS}
    context["seed"] = 17
    return {"context": context, "state_id": "normal" if phase == "normal" else "treatment",
            "timestamp": {"normal": 1, "treatment": 2, "recovery": 3}[phase],
            "verification": {"passed": True, "evidence_ref": "mock:verifier"},
            "routing_verified": True, "routing_evidence_ref": "mock:route"}


def test_catalog_18_and_duplicate_and_missing_sources(tmp_path):
    rows = scenario_v2.load()["l4"]
    result = pressure.catalog(rows, scenario_v2.BACKEND)
    assert len(result) == 18 and all(r["source_files"] and r["adapter_status"] == "unavailable" for r in result)
    with pytest.raises(ValueError):
        pressure.catalog(rows + rows[:1], scenario_v2.BACKEND)
    with pytest.raises(ValueError):
        pressure.catalog(rows, tmp_path)


def test_audit_fairness_and_independent_recovery():
    normal, treatment, recovery = [record(x) for x in ("normal", "treatment", "recovery")]
    injection = {"target": "mock", "receipt_ref": "mock:receipt", "selected": 1, "injected": 1, "observed": True}
    assert pressure.audit_pair("ST06", normal, treatment, recovery, injection)["status"] == "evidence_consistent"
    for key in pressure.FAIR_FIELDS:
        changed = copy.deepcopy(treatment)
        changed["context"][key] = "different"
        assert pressure.audit_pair("ST06", normal, changed, recovery, injection)["status"] == "invalid_evidence"
    for field, value in (("injected", 0), ("selected", 0), ("observed", False), ("receipt_ref", "")):
        changed = dict(injection, **{field: value})
        assert pressure.audit_pair("ST06", normal, treatment, recovery, changed)["status"] == "invalid_evidence"
    changed = copy.deepcopy(recovery)
    changed["verification"]["passed"] = False
    assert pressure.audit_pair("ST06", normal, treatment, changed, injection)["status"] == "invalid_evidence"
    changed = copy.deepcopy(recovery)
    changed["state_id"] = "fresh"
    assert pressure.audit_pair("ST06", normal, treatment, changed, injection)["status"] == "invalid_evidence"


@pytest.mark.parametrize("phase,value", [("normal", float("-inf")), ("recovery", float("inf")),
                                          ("treatment", float("nan"))])
def test_audit_rejects_nonfinite_phase_times(phase, value):
    phases = {name: record(name) for name in ("normal", "treatment", "recovery")}
    phases[phase]["timestamp"] = value
    injection = {"target": "mock", "receipt_ref": "mock:receipt", "selected": 1, "injected": 1, "observed": True}
    assert pressure.audit_pair("ST06", *phases.values(), injection)["status"] == "invalid_evidence"


@pytest.mark.parametrize("field", ["selected", "injected"])
def test_audit_rejects_boolean_as_injection_count(field):
    phases = [record(name) for name in ("normal", "treatment", "recovery")]
    injection = {"target": "mock", "receipt_ref": "mock:receipt", "selected": 1, "injected": 1, "observed": True}
    injection[field] = True
    assert pressure.audit_pair("ST06", *phases, injection)["status"] == "invalid_evidence"


@pytest.mark.parametrize("mode", ["http_429", "http_503", "stream_cut"])
def test_mock_provider_pair(mode):
    import socket
    text = 'data: {"choices":[]}\n\ndata: [DONE]\n\n'
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=text, headers={"content-type": "text/event-stream"}))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    urls = []
    def run(url, phase):
        urls.append(url)
        response = httpx.post(url + "/v1/chat/completions", json={"model": "mock"}, trust_env=False)
        expected = int(mode[-3:]) if phase == "treatment" and mode.startswith("http_") else 200
        cut = phase == "treatment" and mode == "stream_cut"
        passed = response.status_code == expected and ("[DONE]" not in response.text if cut else (expected != 200 or "[DONE]" in response.text))
        result = record(phase)
        result["verification"]["passed"] = passed
        return result
    result = pressure.provider_pair(mode, "http://127.0.0.1:19999", run, transport=transport, port=port)
    assert result["audit"]["status"] == "evidence_consistent", result
    assert urls == [f"http://127.0.0.1:{port}"] * 3
    assert result["full_agent_success"] is None


def test_provider_rejects_unobserved_fault_and_unverified_routing():
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="not an event stream"))
    def run(url, phase):
        httpx.post(url + "/v1/chat/completions", json={}, trust_env=False)
        result = record(phase)
        result["routing_verified"] = False
        return result
    result = pressure.provider_pair("stream_cut", "http://127.0.0.1:19999", run, transport=transport)
    assert result["audit"]["status"] == "invalid_evidence"
    assert result["receipts"]["treatment"]["selected"] == 1
    assert result["receipts"]["treatment"]["injected"] == 0
    with pytest.raises(ValueError):
        pressure.provider_pair("http_429", "http://127.0.0.1:19999", run)
    with pytest.raises(ValueError):
        pressure.provider_pair("http_429", "http://example.com", run, transport=transport)
