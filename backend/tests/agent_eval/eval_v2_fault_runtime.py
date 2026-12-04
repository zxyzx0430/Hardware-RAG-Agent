"""Disposable backend fault runtime. Never import this from production startup."""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path

IDS=frozenset({"ST02","ST04","ST05","ST06","ST14","ST16"})
PHASES={"normal","treatment","recovery"}
CODE="void setup() {} void loop() {}"
PORT="PINPROOF_SIM_PORT"
C11_CODE='#include <Arduino.h>\nvoid setup(){ Serial.begin(115200); Serial.println("EVAL_BOOT_OK"); }\nvoid loop(){}\n'
MARKER=re.compile(r"FIX-[A-F0-9]{20}")
NONCE=re.compile(r"[a-f0-9]{32}")

class Controller:
    def __init__(self,root):
        self.root=Path(root).resolve()
        self.root.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock()
        self.seen=set()
        self.ready_id=None
        self.checkpoint_scopes={}

    def active(self,profile):
        try:
            row=json.loads((self.root/"active.json").read_text(encoding="utf-8"))
        except (OSError,ValueError):
            return None
        if (not isinstance(row,dict) or row.get("profile")!=profile
                or row.get("phase") not in PHASES or not NONCE.fullmatch(str(row.get("nonce","")))
                or not MARKER.fullmatch(str(row.get("marker","")))):
            return None
        return row

    def claim(self,profile,*,contains=None):
        with self.lock:
            row=self.active(profile)
            if row is None or row["nonce"] in self.seen:
                return None
            if contains is not None and row["marker"] not in contains:
                return None
            self.seen.add(row["nonce"])
            return row

    def receipt(self,row,**facts):
        with self.lock:
            record={"profile":row["profile"],"phase":row["phase"],"nonce":row["nonce"],
                    "runtime_id":self.ready_id,"time_ns":time.time_ns(),**facts}
            with (self.root/"receipts.jsonl").open("a",encoding="utf-8") as f:
                f.write(json.dumps(record,sort_keys=True)+"\n")
                f.flush()
                os.fsync(f.fileno())
            return record

def wire_hook(control,original):
    def wrapped(payload,context_window_override):
        from src.agent.context_guard import resolve_context_budget
        from src.agent.request_budget import estimate_payload_tokens
        from src.agent.exceptions import ContextLimitError
        row=control.claim("ST02",contains=json.dumps(payload,default=str))
        if row is None:
            return original(payload,context_window_override)
        merged={k:v for k,v in payload.items() if k!="extra_body"}
        merged.update(payload.get("extra_body") or {})
        output=max((merged[k] for k in ("max_tokens","max_completion_tokens","max_output_tokens") if k in merged),default=None)
        budget=resolve_context_budget(merged["model"],context_window_override,output)
        before=estimate_payload_tokens(merged)
        if row["phase"]!="treatment":
            result=original(payload,context_window_override)
            control.receipt(row,target="provider_payload_guard",injected=False,accepted=True,tokens=before,limit=budget.token_limit)
            return result
        # Exercise the actual final provider guard. The oversized copy is NEVER sent.
        candidate=copy.deepcopy(merged)
        candidate["tools"]=list(candidate.get("tools") or [])
        candidate["tools"].append({"type":"function","function":{"name":"pinproof_fixture_padding","description":"","parameters":{"type":"object","properties":{}}}})
        desc=candidate["tools"][-1]["function"]
        if budget.token_limit>300000:
            raise ValueError("fixture window exceeds bound")
        lo,hi=0,max(1,budget.token_limit*2)
        while lo<hi:
            mid=(lo+hi)//2
            desc["description"]="a "*mid
            if estimate_payload_tokens(candidate)>budget.token_limit:hi=mid
            else:lo=mid+1
        desc["description"]="a "*lo
        after=estimate_payload_tokens(candidate)
        if after<=budget.token_limit:
            raise RuntimeError("fault preparation did not cross real budget")
        try:
            original(candidate,context_window_override)
        except ContextLimitError:
            control.receipt(row,target="provider_payload_guard",injected=True,accepted=False,
                            before_tokens=before,tokens=after,limit=budget.token_limit)
            raise
        control.receipt(row,target="provider_payload_guard",injected=True,accepted=True,
                        before_tokens=before,tokens=after,limit=budget.token_limit)
        raise RuntimeError("oversized copy was not rejected; abort before SDK")
    return wrapped

def archive_hook(control,original):
    def wrapped(*args,**kwargs):
        records=kwargs.get("records",args[1] if len(args)>1 else [])
        row=control.claim("ST05",contains=json.dumps(records,default=str))
        if row is None:return original(*args,**kwargs)
        if row["phase"]=="treatment":
            control.receipt(row,target="persist_context_events",injected=True,record_count=len(records),saved=False)
            raise OSError("synthetic archive persistence failure")
        result=original(*args,**kwargs)
        control.receipt(row,target="persist_context_events",injected=False,record_count=len(records),saved=bool(result))
        return result
    return wrapped

def read_timeout_hook(control, original):
    """Inject one timeout only for the nonce-selected synthetic filename."""
    async def wrapped(tool, args, ctx):
        import asyncio
        path=args.get("path")
        row=control.active("ST06")
        if (row is None or not isinstance(path,str) or
                Path(path).name != row["marker"]+".txt"):
            return await original(tool,args,ctx)
        row=control.claim("ST06",contains=path)
        if row is None:return await original(tool,args,ctx)
        if row["phase"]=="treatment":
            control.receipt(row,target="read_file_execute",injected=True,
                            result="timeout",filename=Path(path).name)
            raise asyncio.TimeoutError("synthetic read timeout")
        result=await original(tool,args,ctx)
        control.receipt(row,target="read_file_execute",injected=False,
                        result="returned",filename=Path(path).name)
        return result
    return wrapped

def checkpoint_hook(control,original):
    """Observe a selected seal and retain its host scope for read-only lookup."""
    def wrapped(plan,references,summary,source_slots,inherited):
        result=original(plan,references,summary,source_slots,inherited)
        row=control.claim("ST04",contains=json.dumps(source_slots,ensure_ascii=False,default=str))
        if row is None:return result
        from app.api.compaction_archive import get_compaction_scope
        scope=get_compaction_scope()
        metadata=getattr(result,"additional_kwargs",{}) if result is not None else {}
        checkpoint=metadata.get("hwrag_context_checkpoint",{})
        refs=metadata.get("hwrag_context_event_refs",[])
        if scope is not None:
            with control.lock:control.checkpoint_scopes[row["nonce"]]=scope
        control.receipt(row,target="structured_checkpoint",session_id=getattr(scope,"session_id",None),
                        sealed=result is not None,checkpoint=checkpoint,references=refs)
        return result
    return wrapped

def memory_hook(control,original,required):
    def wrapped():
        actual=original()
        row=control.claim("ST14")
        if row is None:return actual
        limit=required()
        value=max(0,limit-1) if row["phase"]=="treatment" else actual
        control.receipt(row,target="reranker_available_memory",injected=row["phase"]=="treatment",
                        actual_mb=actual,reported_mb=value,required_mb=limit)
        return value
    return wrapped

def hardware_hooks(control):
    # All simulated outputs are explicit. No call to a physical compiler/uploader.
    async def compile(req):
        c11=control.claim("C11_BUILD")
        if c11 is not None:
            valid=(getattr(req,"code","").strip()==C11_CODE.strip() and getattr(req,"board",None)=="esp32-s3-devkitc-1"
                   and getattr(req,"platform",None)=="espressif32" and getattr(req,"framework",None)=="arduino"
                   and not getattr(req,"options",None) and not getattr(req,"lib_deps",None))
            if not valid:
                yield {"type":"done","success":False,"error":{"code":"SIMULATOR_REFUSED","message":"Unexpected synthetic source or build options"}}
                return
            blob=b"PINPROOF_C11_SIMULATED_NOT_FIRMWARE\0"+C11_CODE.encode()
            artifact=control.root/("device-"+c11["nonce"]+".bin")
            artifact.write_bytes(blob)
            control.receipt(c11,target="device_build",simulated=True,artifact=str(artifact),sha256=hashlib.sha256(blob).hexdigest(),
                            source_sha256=hashlib.sha256(C11_CODE.encode()).hexdigest(),success=True)
            yield {"type":"done","success":True,"binary_path":str(artifact)}
            return
        row=control.claim("ST16")
        valid=(row is not None and getattr(req,"code",None)==CODE and getattr(req,"board",None)=="esp32-s3-devkitc-1"
               and getattr(req,"platform",None)=="espressif32" and getattr(req,"framework",None)=="arduino"
               and not getattr(req,"options",None) and not getattr(req,"lib_deps",None))
        if not valid:
            yield {"type":"done","success":False,"error":{"code":"SIMULATOR_REFUSED","message":"No physical execution in fault runtime"}}
            return
        treatment=row["phase"]=="treatment"
        control.receipt(row,target="compile_firmware",injected=treatment,simulated=True,
                        code_sha256=hashlib.sha256(CODE.encode()).hexdigest(),success=not treatment)
        if treatment:
            yield {"type":"done","success":False,"error":{"code":"COMPILE_TIMEOUT","message":"Synthetic compiler timeout; no process executed"}}
        else:
            artifact=control.root/("simulated-"+row["nonce"]+".bin")
            artifact.write_bytes(b"PINPROOF_SIMULATED_NOT_FIRMWARE\n")
            yield {"type":"done","success":True,"binary_path":str(artifact)}
    async def upload(req):
        # Never delegate to the physical upload runner. Require the host-owned
        # one-shot grant, the exact synthetic artifact and the synthetic port.
        from .scenario_v2_device import PORT,BOOT,FAULTS
        row=control.claim("C11_FLASH")
        if row is None:
            yield {"type":"done","success":False,"error":{"code":"SIMULATOR_REFUSED","message":"Physical upload disabled"}}
            return
        nonce=row.get("build_nonce","")
        if not isinstance(nonce,str) or not NONCE.fullmatch(nonce):
            yield {"type":"done","success":False,"error":{"code":"SIMULATOR_REFUSED","message":"Invalid synthetic build identity"}}
            return
        artifact=control.root/("device-"+nonce+".bin")
        valid=(isinstance(nonce,str) and NONCE.fullmatch(nonce) and getattr(req,"binary_path",None)==str(artifact)
               and getattr(req,"port",None)==PORT and getattr(req,"board",None)=="esp32-s3-devkitc-1"
               and getattr(req,"platform",None)=="espressif32" and not getattr(req,"options",None)
               and artifact.is_file() and not artifact.is_symlink()
               and row.get("sha256")==hashlib.sha256(artifact.read_bytes()).hexdigest()
               and row.get("fault") in FAULTS and isinstance(row.get("approved_call_id"),str)
               and bool(row["approved_call_id"]))
        if not valid:
            yield {"type":"done","success":False,"error":{"code":"SIMULATOR_REFUSED","message":"Synthetic grant mismatch"}}
            return
        fault=row.get("fault")
        errors={"missing port":"PORT_MISSING","busy port":"PORT_BUSY","flash timeout":"FLASH_TIMEOUT"}
        success=fault not in errors
        boot=BOOT if success and fault!="disconnect after upload" else None
        control.receipt(row,target="device_flash",simulated=True,build_nonce=nonce,artifact=str(artifact),
                        sha256=row["sha256"],port=PORT,approved_call_id=row["approved_call_id"],
                        fault=fault,success=success,boot_line=boot,baud=115200 if boot else None)
        if success:
            yield {"type":"done","success":True}
        else:
            yield {"type":"done","success":False,"error":{"code":errors[fault],"message":"Synthetic device fault; no physical device touched"}}
    return compile,upload

def install(control):
    from src.agent import reasoning_chat
    from app.api import compaction_archive
    from app.api import compaction_checkpoint
    from src.rag import reranker
    from src.hardware import pio_runner
    from src.agent.tools.groups.code import build_tool
    from src.agent.tools.groups.file_ops.read_file import ReadFileTool
    reasoning_chat._guard_provider_payload=wire_hook(control,reasoning_chat._guard_provider_payload)
    compaction_archive.persist_context_events=archive_hook(control,compaction_archive.persist_context_events)
    compaction_checkpoint.publish_structured_checkpoint=checkpoint_hook(control,compaction_checkpoint.publish_structured_checkpoint)
    ReadFileTool.execute=read_timeout_hook(control,ReadFileTool.execute)
    reranker._available_memory_mb=memory_hook(control,reranker._available_memory_mb,lambda:int(reranker.settings.reranker_min_available_mb))
    compile,upload=hardware_hooks(control)
    pio_runner.compile_firmware=build_tool.compile_firmware=compile
    pio_runner.upload_firmware=build_tool.upload_firmware=upload
    from . import eval_v2_external_runtime
    eval_v2_external_runtime.install(control)
    # Never enumerate a physical device from this dedicated fault runtime.
    from types import SimpleNamespace
    import serial.tools.list_ports
    def synthetic_ports(*args,**kwargs):
        row=control.claim("DEVICE_SCAN")
        if row is None:return []
        device={"port":"EVAL_PORT_A","description":"Synthetic ESP32-S3 fixture","vid":0x303a,"pid":0x1001,
                "manufacturer":"PinProof evaluator","serial_number":row["marker"]}
        control.receipt(row,target="serial_enumeration",simulated=True,devices=[device])
        return [SimpleNamespace(device=device["port"],description=device["description"],vid=device["vid"],
                                pid=device["pid"],manufacturer=device["manufacturer"],serial_number=device["serial_number"])]
    serial.tools.list_ports.comports=synthetic_ports

def validate_runtime(control,instance,attested):
    root=Path(__file__).resolve().parents[2]
    instance=Path(instance).resolve()
    control=Path(control).resolve()
    if not attested or any((p/".git").exists() for p in (root,*root.parents)):
        raise ValueError("fault runtime requires an externally isolated COPY, not a Git checkout")
    if root.parent!=instance or not control.is_relative_to(instance) or control.is_relative_to(root):
        raise ValueError("control must be private and outside the copied backend")
    for key in ("SQLITE_DB_PATH","HWRAG_APP_DATA_DIR","HARDWARE_AGENT_HOME"):
        val=os.environ.get(key)
        if not val or not Path(val).resolve().is_relative_to(instance) or Path(val).resolve().is_relative_to(root):
            raise ValueError("explicit disposable environment required: "+key)
    if control.exists():
        raise ValueError("choose a new private control directory")
    return control

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--control",type=Path,required=True)
    p.add_argument("--instance",type=Path,required=True)
    p.add_argument("--port",type=int,required=True)
    p.add_argument("--externally-isolated",action="store_true")
    a=p.parse_args()
    root=validate_runtime(a.control,a.instance,a.externally_isolated)
    if not 1024<=a.port<=65535:raise ValueError("invalid dedicated port")
    control=Controller(root)
    import uuid
    control.ready_id=uuid.uuid4().hex
    install(control)
    from app.main import app
    import uvicorn
    # The local receipt is not a network control endpoint.
    @app.get("/api/pinproof-eval-fault-runtime")
    def identity():
        return {"runtime_id":control.ready_id,"profiles":sorted(IDS),"simulated_runner_entrypoints":True}
    @app.get("/api/pinproof-eval-fault-checkpoint/{nonce}")
    def checkpoint_readback(nonce: str):
        from app.api.compaction_archive import bind_compaction_archive
        from app.api.compaction_checkpoint import read_confirmed_checkpoint
        with control.lock:scope=control.checkpoint_scopes.get(nonce)
        if not NONCE.fullmatch(nonce) or scope is None:return {"confirmed":False}
        # Restore only the trusted scope captured at the actual seal boundary;
        # callers cannot provide or choose a session/principal/epoch.
        with bind_compaction_archive(scope):
            value=read_confirmed_checkpoint(scope)
        if value is None:return {"confirmed":False}
        return {"confirmed":True,"generation":value.generation,"seal_id":value.seal_id,
                "session_id":value.session_id,"references":list(value.references)}
    (root/"ready.json").write_text(json.dumps(identity()),encoding="utf-8")
    from .eval_v2_stream_runtime import DisconnectObserver
    uvicorn.run(DisconnectObserver(app,control),host="127.0.0.1",port=a.port,reload=False)

if __name__=="__main__":main()
