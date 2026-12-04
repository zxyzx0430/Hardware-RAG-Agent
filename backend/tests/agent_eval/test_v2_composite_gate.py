"""Strict-evidence admission mutations: no model calls."""
from copy import deepcopy
import pytest
from .eval_v2_composite_gate import deficiencies

def bundle(case):
    baseline={"red":{"status":"fail"},"green":{"status":"pass","passed":True}}
    oracle={"status":"pass","passed":True}
    source={"passed":True}
    durable={"passed":True,"run_id":"r1","change_ids":["c1"],"initial_sha256":{"a":"b"},
             "final_sha256":{"a":"c"},"durable_event_count":12}
    if case=="C02":
        for row in [*baseline.values(),oracle]:row["observer"]="host_owned_bus_rpc"
    else:
        baseline["green"]["compiler"]="trusted-g++"
        oracle["compiler_evidence"]={"passed":True,"compiler":"trusted-g++",
              "preprocessor_sha256":"a","header_sha256":"b"}
        durable["final_sha256"]["pins.h"]="b"
    return baseline,oracle,source,durable

@pytest.mark.parametrize("case",["C02","C03"])
def test_complete_evidence_and_independent_missing_sections(case):
    values=bundle(case)
    assert deficiencies(case,*values)==[]
    for i in range(len(values)):
        bad=list(deepcopy(values));bad[i]=None
        assert deficiencies(case,*bad)

@pytest.mark.parametrize("case",["C02","C03"])
def test_reject_green_only_or_bypassed_oracle(case):
    baseline,oracle,source,durable=bundle(case)
    baseline["red"]["status"]="pass"
    assert deficiencies(case,baseline,oracle,source,durable)
    baseline,oracle,source,durable=bundle(case)
    if case=="C02":oracle["observer"]="candidate_owned"
    else:oracle["compiler_evidence"]["compiler"]="other"
    assert deficiencies(case,baseline,oracle,source,durable)

@pytest.mark.parametrize("key",["run_id","change_ids","initial_sha256","final_sha256","durable_event_count"])
def test_durable_evidence_cannot_be_omitted(key):
    baseline,oracle,source,durable=bundle("C02")
    durable.pop(key)
    assert deficiencies("C02",baseline,oracle,source,durable)

def test_c03_preprocessed_header_must_be_the_durable_final_header():
    baseline,oracle,source,durable=bundle("C03")
    assert deficiencies("C03",baseline,oracle,source,durable)==[]
    durable["final_sha256"]["pins.h"]="different-header"
    assert deficiencies("C03",baseline,oracle,source,durable)
