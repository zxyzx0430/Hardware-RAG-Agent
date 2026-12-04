"""Receipt gates for the isolated, synthetic-only runtime preflight."""
from copy import deepcopy
from .eval_v2_runtime_launcher import REQUIRED_CHECKS, valid_receipt


def receipt():
    return {"status":"pass", "checks":[{"name":name,"passed":True} for name in REQUIRED_CHECKS],
            "formal_agent_runs":0, "os_isolation_attested":False, "physical_devices":False,
            "embedding":"synthetic deterministic loopback; no model quality evidence"}


def test_complete_receipt_passes():
    assert valid_receipt(receipt(),0)


def test_missing_duplicate_or_failed_checks_rejected():
    for change in ("missing", "duplicate", "failed"):
        r=receipt()
        if change=="missing": r["checks"].pop()
        if change=="duplicate": r["checks"][-1]=deepcopy(r["checks"][0])
        if change=="failed": r["checks"][0]["passed"]=False
        assert not valid_receipt(r,0)


def test_never_accepts_formal_runs_or_attestation_or_physical_devices():
    for key,value in (("formal_agent_runs",1),("os_isolation_attested",True),("physical_devices",True),
                      ("embedding","real model")):
        r=receipt();r[key]=value
        assert not valid_receipt(r,0)
    assert not valid_receipt(receipt(),1)
    r=receipt();r["checks"][0]["name"]=[]
    assert not valid_receipt(r,0)
