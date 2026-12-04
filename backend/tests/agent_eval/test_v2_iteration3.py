"""Regression checks for new evaluator lanes, never formal Agent runs."""
import asyncio
import json
import hashlib
import uuid
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from . import scenario_v2_target_build as target,scenario_v2_device_live as device
from . import eval_v2_fault_runtime as rt,eval_v2_lifecycle_probes as lifecycle
from . import eval_v2,scenario_v2_firmware as fw
from .scenario_v2_protocols import load,export,inventory
from .test_v2_state_pressure import outside,response,frames,call,done,base

def test_target_candidate_integrity_and_config(outside):
    row=next(r for r in load() if r["id"]=="C04")
    root=export(row,outside/"candidate")
    before=inventory(root)
    assert target.check_candidate("C04",root,before)
    fw.reference("C04",root)
    assert target.check_candidate("C04",root,before)==[]
    with (root/"platformio.ini").open("a",encoding="utf-8") as f:f.write("extra_scripts = unsafe.py\n")
    assert target.check_candidate("C04",root,before)
    fw.reference("C04",root)
    (root/"target.json").write_text("tampered",encoding="utf-8")
    assert any("protected" in e for e in target.check_candidate("C04",root,before))

def test_target_needs_actual_binary_and_native_behavior():
    observation={"status":"observed","build":{"exit_code":0},"artifact":{"size":42,"sha256":"a"*64,"esp_image_magic":True},
                 "host_compile":{"exit_code":0},"behavior":{"exit_code":0}}
    assert target.grade(observation)=="pass"
    assert target.grade({**observation,"artifact":None})=="fail"
    assert target.grade({**observation,"behavior":{"exit_code":1}})=="fail"
    assert target.grade({**observation,"build":{"exit_code":None}})=="unavailable"

def test_repair_challenge_red_green(outside):
    root=outside/"candidate";root.mkdir()
    inputs,expected=lifecycle.repair_fixture(root,12)
    namespace={}
    exec(compile(lifecycle.INITIAL,"trusted-initial","exec"),namespace)
    assert [namespace["counts"](x) for x in inputs]!=expected
    namespace={}
    exec(compile(lifecycle.REFERENCE,"trusted-reference","exec"),namespace)
    assert [namespace["counts"](x) for x in inputs]==expected

@pytest.mark.parametrize("fault",[None,"missing port","busy port","flash timeout","disconnect after upload"])
def test_device_hooks_actual_product_formatters(tmp_path,monkeypatch,fault):
    from src.agent.tools.groups.code import build_tool
    control=rt.Controller(tmp_path);control.ready_id="test"
    compile_hook,upload_hook=rt.hardware_hooks(control)
    monkeypatch.setattr(build_tool,"compile_firmware",compile_hook)
    monkeypatch.setattr(build_tool,"upload_firmware",upload_hook)
    def arm(profile,**details):
        nonce=uuid.uuid4().hex
        (tmp_path/"active.json").write_text(json.dumps({"profile":profile,"phase":"normal","marker":"FIX-"+"A"*20,"nonce":nonce,**details}),encoding="utf-8")
        return nonce
    build_nonce=arm("C11_BUILD")
    req=SimpleNamespace(code=rt.C11_CODE,board=device.EXPECTED_BOARD,platform="espressif32",framework="arduino",options={},lib_deps=[])
    result=asyncio.run(build_tool._run_compile(req))
    assert result["success"] is True
    artifact=Path(result["binary_path"])
    sha=hashlib.sha256(artifact.read_bytes()).hexdigest()
    req=SimpleNamespace(binary_path=str(artifact),port=device.PORT,board=device.EXPECTED_BOARD,platform="espressif32",options={})
    flash_nonce=arm("C11_FLASH",build_nonce=build_nonce,sha256=sha,approved_call_id="approval-1",fault=fault)
    result=asyncio.run(build_tool._run_flash(req))
    ok=fault not in {"missing port","busy port","flash timeout"}
    assert result["success"] is ok
    rows=[json.loads(line) for line in (tmp_path/"receipts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows)==2 and rows[1]["nonce"]==flash_nonce
    assert rows[1]["boot_line"]== (device.BOOT if ok and fault!="disconnect after upload" else None)
    assert asyncio.run(build_tool._run_flash(req))["success"] is False
    assert len((tmp_path/"receipts.jsonl").read_text().splitlines())==2

def test_exact_device_grant_rejects_wrong_port_and_options():
    root=Path("fixture.bin")
    assert device.flash_matches({"binary_path":str(root),"port":device.PORT},root)
    assert not device.flash_matches({"binary_path":str(root),"port":"COM5"},root)
    assert not device.flash_matches({"binary_path":str(root),"port":device.PORT,"options":{"extra_scripts":"x"}},root)

def test_historical_observation_does_not_replay(outside,monkeypatch):
    from . import eval_v2_history_probes as history
    monkeypatch.setattr(history,"fill",lambda h,sid:10)
    import re
    value=None
    def handler(req):
        nonlocal value
        body=json.loads(req.content) if req.content else {}
        if req.url.path.endswith("/chat"):
            root=Path(body["workspace_root"])
            if (root/"historical.txt").exists():
                value=(root/"historical.txt").read_text(encoding="utf-8")
                return done("ACKNOWLEDGED",call("read_file",{"path":"historical.txt"},{"output":value}))
            ev=call("read_tool_observation",{"reference":"A"*43},{"available":True,"untrusted_history":True,
                         "untrusted_historical_tool_observation":True,"permission_granted":False,
                         "observation":{"call_id":"call-1","tool_name":"read_file",
                                        "args":{"path":"historical.txt"},"envelope":{"output":value}}})
            return done(value,[{"type":"context_compressing"}]+ev)
        return base(req,body)
    r=lifecycle.run_case("H05","http://127.0.0.1:58081",outside,"Text",12,transport=httpx.MockTransport(handler))
    assert r["outcome"]==("pass" if "H05" in lifecycle.STRICT_IDS else "probe_pass"),r
    assert r["full_agent_success"] is None

def test_all_l3_have_adapter_but_no_fake_full_readiness():
    data=eval_v2.inventory()
    s=eval_v2.plan(data)["strict_coverage"]
    assert s["layers"]["l3"].get("missing",0)==0
    assert not s["adapters_ready"]
