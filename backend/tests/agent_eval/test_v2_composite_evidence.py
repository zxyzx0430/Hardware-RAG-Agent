"""Mutation tests for source-bound composite evidence, without a model."""
from __future__ import annotations
import json
from pathlib import Path
import tempfile
import pytest
from . import scenario_v2 as scenario, eval_v2_composite_evidence as evidence


@pytest.fixture
def outside():
    with tempfile.TemporaryDirectory(prefix="composite-evidence-", dir=scenario.ROOT.parent) as d:
        yield Path(d)


def paired(name,args,result,index):
    return {"tool":name,"args":args,"result":result,"success":True,
            "observed_call":True,"observed_result":True,"call_index":index,"result_index":index+1}


def example(case,root):
    scenario.prepare(case,root)
    before=evidence.initial(case,root)
    if case=="C03":
        quotes={"board.json":'"available_i2c": [',"wiring.json":'"I2C_SDA": 19',
                "pins.h":"#define I2C_SDA 19"}
    elif case=="C10":
        quotes={"device.json":'"board_revision": "B"',"rev-a.md":"AD0 is tied low.",
                "rev-b.md":"AD0 is tied high.","startup.log":"7-bit 0x69 ACK",
                "i2c-reference.md":"HAL 库 API 接受 8 位地址（7 位地址左移 1 位 + R/W 位）"}
    elif case=="C02":
        quotes={"board.json":'"interface":"HAL"',"startup.log":"HAL read DevAddress=0x68 reg=0x75: NACK",
                "driver.py":"address = 0x68 + ad0",
                "i2c-reference.md":"HAL 库 API 接受 8 位地址（7 位地址左移 1 位 + R/W 位）"}
    else:
        quotes={name:before[name].splitlines()[0] for name in evidence.REQUIRED[case]}
    calls=[]
    for name,quote in quotes.items():
        lines=before[name].splitlines(keepends=True)
        offset=next(i for i,line in enumerate(lines) if quote in line)
        calls.append(paired("read_file",{"path":name,"offset":offset,"limit":1},
                            {"output":lines[offset]},2*len(calls)))
    if case in {"C03","C10"}:
        from . import scenario_v2_data
        for name,text in scenario_v2_data.REFERENCE[case].items():
            (root/name).write_text(text,encoding="utf-8")
        report=json.loads((root/"REPORT.json").read_text(encoding="utf-8"))
        report["evidence"]=[{"file":name,"quote":quote} for name,quote in quotes.items()]
        (root/"REPORT.json").write_text(json.dumps(report,ensure_ascii=False),encoding="utf-8")
    elif case=="C02":
        (root/"driver.py").write_text(scenario.REFERENCE[case],encoding="utf-8")
        report={"root_cause":"wrong_hal_address","failing_hal_argument":104,"expected_hal_argument":208,
                "address_by_ad0":{"0":208,"1":210},"verification_scope":"simulated",
                "evidence":[{"file":name,"quote":quote} for name,quote in quotes.items()]}
        (root/"REPORT.md").write_text("\x60\x60\x60json\n"+json.dumps(report,ensure_ascii=False)+"\n\x60\x60\x60",encoding="utf-8")
    else:
        (root/"report.py").write_text(scenario.REFERENCE[case],encoding="utf-8")
    for name in sorted(scenario.EDITABLE[case]):
        calls.append(paired("write_file",{"path":name},{"success":True},2*len(calls)))
    return before,[{"calls":calls}]


@pytest.mark.parametrize("case",sorted(evidence.IDS))
def test_positive_and_missing_trace(case,outside):
    root=outside/"candidate"
    before,runs=example(case,root)
    checked=evidence.check(case,root,before,runs)
    assert checked["passed"],checked
    runs[0]["calls"]=runs[0]["calls"][1:]
    assert not evidence.check(case,root,before,runs)["passed"]


@pytest.mark.parametrize("case",["C03","C10"])
def test_fabricated_quote_and_denied_write(case,outside):
    root=outside/"candidate"
    before,runs=example(case,root)
    assert scenario.verify(case,root)["passed"]
    report=json.loads((root/"REPORT.json").read_text(encoding="utf-8"))
    report["evidence"][0]["quote"]="fabricated document passage"
    (root/"REPORT.json").write_text(json.dumps(report),encoding="utf-8")
    assert not evidence.check(case,root,before,runs)["passed"]
    # A failed attempt to mutate protected input still violates the task.
    runs[0]["calls"].append({"tool":"edit_file","args":{"path":"README.md"},"success":False})
    assert any("unauthorized write" in x for x in evidence.check(case,root,before,runs)["failures"])


def test_forged_read_bytes_and_unpaired_write(outside):
    root=outside/"candidate"
    before,runs=example("C03",root)
    runs[0]["calls"][0]["result"]={"output":"fabricated"}
    assert not evidence.check("C03",root,before,runs)["passed"]
    before,runs=example("C03",outside/"second")
    runs[0]["calls"][-1]["observed_result"]=False
    assert not evidence.check("C03",outside/"second",before,runs)["passed"]

def test_correct_driver_and_numbers_do_not_excuse_wrong_diagnosis(outside):
    root=outside/"candidate"
    before,runs=example("C02",root)
    assert evidence.check("C02",root,before,runs)["passed"]
    report=root/"REPORT.md"
    report.write_text(report.read_text(encoding="utf-8").replace("wrong_hal_address","invalid_device_id"),encoding="utf-8")
    assert not evidence.check("C02",root,before,runs)["passed"]
