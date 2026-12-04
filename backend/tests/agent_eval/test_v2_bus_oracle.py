"""Host-owned C02 bus protocol; trusted references only in these tests."""
import pytest
from .eval_v2_bus_oracle import BusOracle,InvalidObservation,observe_bus
from . import eval_v2_oracles as oracle,scenario_v2 as scenario
from .test_v2_state_pressure import outside

@pytest.mark.parametrize("ad0",[0,1])
@pytest.mark.parametrize("fault",["ok","read_error","write_error","write_false"])
def test_host_owned_bus_faults(ad0,fault):
    host=BusOracle((ad0,0x68,fault))
    address=(0x68+ad0)<<1
    response=host.accept({"op":"read","args":[address,0x75]})
    assert ("error" in response)==(fault=="read_error")
    if fault!="read_error":
        assert response=={"value":0x68}
        response=host.accept({"op":"write","args":[address,0x6b,0]})
        assert ("error" in response)==(fault=="write_error")
        if fault!="write_error":assert response["value"] is (fault=="ok")
    host.accept({"op":"return","value":fault=="ok"})
    with pytest.raises(InvalidObservation):host.accept({"op":"read","args":[address,0x75]})
    assert len(host.calls)==(1 if fault=="read_error" else 2)

@pytest.mark.parametrize("forged",[{"op":"return","value":1},{"op":"log","args":[]},
    {"op":"read","args":[True,0x75]},{"op":"write","args":[208,107,0],"calls":[]}])
def test_forged_or_malformed_frames_rejected(forged):
    host=BusOracle((0,0x68,"ok"))
    with pytest.raises(InvalidObservation):host.accept(forged)

def test_candidate_cannot_add_observations_to_return():
    host=BusOracle((0,0x68,"ok"))
    with pytest.raises(InvalidObservation):
        host.accept({"op":"return","value":True,"calls":[["read",208,117]]})
    assert not host.calls

def test_actual_container_rejects_forged_log_and_accepts_reference(outside):
    root=scenario.prepare("C02",outside/"candidate")
    red=oracle.verify("C02",root,47)
    if red["status"]=="unavailable":
        pytest.skip("pinned Docker verifier unavailable")
    assert red["status"]=="fail",red
    (root/"driver.py").write_text(scenario.REFERENCE["C02"],encoding="utf-8")
    green=oracle.verify("C02",root,47)
    assert green["status"]=="pass" and green["observer"]=="host_owned_bus_rpc",green
    (root/"driver.py").write_text("""def initialize(bus,ad0):
    addr=(0x68+ad0)<<1
    bus.log.append(["read",addr,0x75])
    if bus.who==0x68 and bus.fail!="read_error":
        bus.log.append(["write",addr,0x6B,0])
    return bus.who==0x68 and bus.fail=="ok"
""",encoding="utf-8")
    forged=oracle.verify("C02",root,47)
    assert forged["status"]=="fail",forged
    (root/"driver.py").write_text("def initialize(bus,ad0): return True\n",encoding="utf-8")
    assert oracle.verify("C02",root,47)["status"]=="fail"
