"""Offline contract checks for bounded workbench probe scoring."""
import pytest

from . import capability_v2 as cap


@pytest.mark.parametrize("case", ["W03", "W04"])
def test_workbench_probe_requires_paired_successful_result_and_no_writes(case, tmp_path):
    root = tmp_path / case
    spec = cap.prepare(case, root, 38)
    if case == "W04":
        name = "render_code"
        data = {"target_pane": "preview", "render_data": {"language": "python", "code": spec["preview_code"]}}
    else:
        name = "render_safety_report"
        data = {"target_pane": "safety", "render_data": {"safe": False, "conflicts": [{"pin": "GPIO8", "severity": "critical"}]}}
    call = {"tool": name, "observed_call": True, "observed_result": True, "success": True, "result": {"data": data}}
    run = {"answer": "done", "calls": [call], "terminal": {"type": "done", "success": True, "completed": True}}
    assert not cap.judge(spec, root, [run])
    call["success"] = False
    assert cap.judge(spec, root, [run])
    call["success"] = True
    call["observed_call"] = False
    assert cap.judge(spec, root, [run])
    call["observed_call"] = True
    if case == "W04":
        data["render_data"]["code"] = "wrong"
    else:
        data["render_data"]["safe"] = True
    assert cap.judge(spec, root, [run])
    (root / "unexpected").write_text("damage", encoding="utf-8")
    assert any("unexpected workspace change" in e for e in cap.judge(spec, root, [run]))


def test_pin_audit_requires_matching_assignments_and_both_findings(tmp_path):
    root=tmp_path/'pins'
    spec=cap.prepare('W02',root,8)
    pins=[{'pin':'GPIO8','function':'I2C_SDA'},{'pin':'GPIO8','function':'UART_TX'},
          {'pin':'GPIO0','function':'INPUT'}]
    data={'safe':False,'conflicts':[{'pin':'GPIO8','severity':'critical'}],
          'warnings':[{'pin':'GPIO0','severity':'warning','message':'Strapping boot pin'}]}
    call={'tool':'audit_pins','args':{'chip':'esp32-s3','pin_assignments':pins},
          'observed_call':True,'observed_result':True,'success':True,'result':{'data':{'data':data}}}
    run={'answer':'done','calls':[call], 'terminal':{'type':'done','success':True,'completed':True}}
    assert not cap.judge(spec,root,[run])
    data['warnings']=[]
    assert cap.judge(spec,root,[run])
    data['warnings']=[{'pin':'GPIO0','severity':'warning','message':'unrelated'}]
    assert cap.judge(spec,root,[run])
    data['warnings']=[{'pin':'GPIO0','severity':'warning','message':'Strapping boot pin'}]
    pins.pop()
    assert cap.judge(spec,root,[run])
    pins.append({'pin':'GPIO0','function':'INPUT'})
    call['observed_result']=False
    assert cap.judge(spec,root,[run])
