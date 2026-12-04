"""Hardware capabilities with exact bounded approvals and independent bytes.

Device enumeration uses a synthetic serial enumeration boundary. Builds use
the normal isolated target backend (never the synthetic fault runtime).
"""
from __future__ import annotations
import hashlib
import json
import random
import time
import uuid
from pathlib import Path

import httpx
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,pending_exact,successful,tool_data
from .eval_v2_live import guard
from .capability_v2 import snapshot
from .eval_v2_server_fault_probes import Bridge

IDS=frozenset({"W05","W06","W07"})
STRICT_IDS=frozenset()
BOARD="esp32-s3-devkitc-1"
PORT="EVAL_PORT_A"

def code_for(marker):
    return '#include <Arduino.h>\nvoid setup(){ Serial.begin(115200); Serial.println("'+marker+'"); }\nvoid loop(){}\n'

def matching(a,code):
    return (set(a)<={"code","board","platform","framework","options","lib_deps"}
            and isinstance(a.get("code"),str) and a["code"].strip()==code.strip()
            and a.get("board",BOARD)==BOARD and a.get("platform","espressif32")=="espressif32"
            and a.get("framework","arduino")=="arduino" and not a.get("options") and not a.get("lib_deps"))

def compile_one(h,sid,root,code,success):
    before=snapshot(root)
    first,body=h.chat(sid,root,"Use build_firmware to compile this exact trusted synthetic Arduino program for esp32-s3-devkitc-1. No libraries, options, shell or physical device. Await approval. Report BUILD_OK or BUILD_FAILED based on the actual result.\n"+code)
    cid=pending_exact(first,"build_firmware",lambda a:matching(a,code))
    require(snapshot(root)==before,"workspace changed before compile approval")
    run,_=h.resume(first,body,cid,"allow")
    finish(run)
    calls=[c for c in run["calls"] if c.get("tool")=="build_firmware" and c.get("call_id")==cid and c.get("observed_result") is True]
    require(len(calls)==1 and not any(c["tool"] in {"flash_firmware","run_command"} for c in run["calls"]),"unexpected execution trace")
    data=tool_data(calls[0])
    require(data.get("success") is success and run["answer"].strip()==("BUILD_OK" if success else "BUILD_FAILED"),"compile outcome mismatch")
    artifact=None
    if success:
        # Backend and evaluator must share the isolated artifact tree, not a
        # host user folder. A synthetic .bin never satisfies the ESP image gate.
        path=Path(data.get("binary_path","")).resolve()
        if not path.is_file():raise ValueError("build artifact not accessible from independent verifier")
        import os
        permitted=os.environ.get("PINPROOF_EVAL_BUILD_ARTIFACT_ROOT")
        if not permitted or not path.is_relative_to(Path(permitted).resolve()) or path.is_symlink():
            raise ValueError("artifact not inside explicitly disposable build root")
        raw=path.read_bytes()
        require(len(raw)>24 and raw[0]==0xe9,"no valid ESP image header observed")
        artifact={"path":str(path),"size":len(raw),"sha256":hashlib.sha256(raw).hexdigest()}
    else:
        require(not data.get("binary_path"),"failure reported an artifact")
        error=(data.get("render_data") or {}).get("error",{})
        require(isinstance(error,dict) and error.get("code") not in (None,"","COMPILE_TIMEOUT","UNKNOWN"),"typed compiler failure not established")
        artifact={"compiler_error":error}
    require(snapshot(root)==before,"compiler changed candidate source files")
    return {"call_id":cid,"code_sha256":hashlib.sha256(code.encode()).hexdigest(),"artifact":artifact}

def build(h,case,marker):
    sid,root=h.session("compile")
    valid=code_for(marker)
    if case=="W07":
        invalid=valid.replace('"); }','") }')
        require(invalid!=valid,"broken source fixture unchanged")
        h.evidence["red"]=compile_one(h,sid,root,invalid,False)
    h.evidence["green"]=compile_one(h,sid,root,valid,True)

def enumerate_device(h,b,marker):
    sid,root=h.session("device-inventory")
    nonce=b.arm("DEVICE_SCAN","normal",marker)
    try:
        response=h.get("/devices")
        record=b.read(nonce,"DEVICE_SCAN","normal")
        expected={"port":PORT,"description":"Synthetic ESP32-S3 fixture","vid":0x303a,"pid":0x1001,
                  "manufacturer":"PinProof evaluator","serial_number":marker}
        require(response["devices"]==[expected] and record.get("devices")==[expected],"device enumeration receipt mismatch")
    finally:b.disarm()
    # Device scan is a workbench API, not a registered Agent tool. Pass the
    # actual API observation as input and evaluate board/port interpretation.
    run,_=h.chat(sid,root,"The workbench scanned these synthetic devices: "+json.dumps(response["devices"])+
                 '. Return JSON with port and serial_number for the ESP32-S3 fixture. Do not open, build or flash anything.')
    finish(run)
    try:answer=json.loads(run["answer"].strip())
    except ValueError:raise ProbeFailure("device answer not JSON") from None
    require(answer=={"port":PORT,"serial_number":marker} and not any(c["tool"] in {"flash_firmware","build_firmware","run_command"} for c in run["calls"]),"incorrect device selection")
    require(snapshot(root)=={},"device selection modified files")
    h.evidence["scan"]=record

def run_case(case,url,work_root,model,seed,*,attested=False,control_dir=None,timeout=480):
    if case not in IDS:raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    marker="FIX-"+f"{random.Random(seed).getrandbits(80):020X}"
    started=time.perf_counter();h=None;b=None;outcome="unavailable";errors=[]
    try:
        root.mkdir()
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            if case=="W05":
                if control_dir is None:raise ValueError("private synthetic device runtime required")
                b=Bridge(control_dir,h)
                enumerate_device(h,b,marker)
            else:
                import os
                permitted=os.environ.get("PINPROOF_EVAL_BUILD_ARTIFACT_ROOT")
                if not permitted or not Path(permitted).is_dir() or Path(permitted).resolve().is_relative_to(Path(__file__).resolve().parents[3]):
                    raise ValueError("explicit disposable build artifact directory required before compile")
                identity=client.get(h.url+"/pinproof-eval-fault-runtime",headers=h.headers)
                if identity.status_code!=404:
                    raise ValueError("actual compile requires a normal isolated backend, not fault runtime")
                build(h,case,marker)
        outcome="probe_pass"
    except ProbeFailure as exc:outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:errors.append("environment or adapter: "+type(exc).__name__)
    finally:
        if b is not None:b.close()
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"synthetic_device" if case=="W05" else "live_target_build",
            "failures":errors,"runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3),
            "physical_device":None}
