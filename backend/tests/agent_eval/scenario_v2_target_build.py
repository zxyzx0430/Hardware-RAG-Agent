"""Offline target build and native behavioral verification for L3 firmware tasks.

The image must contain a frozen PlatformIO toolchain, espressif32 7.0.1, its
Arduino packages, g++ and Python. Candidate files are read-only; no user
directories, network, Docker socket or devices are mounted. Build config
is reconstructed from the fixture instead of executing candidate hooks.
"""
from __future__ import annotations
import configparser
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
import httpx
from . import scenario_v2_firmware as fw
from .scenario_v2_protocols import load,export,inventory
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish
from .eval_v2_live import guard

IDS=fw.IDS
EXPECTED={"platform":"espressif32@7.0.1","board":"esp32-s3-devkitc-1","framework":"arduino","monitor_speed":"115200"}
# The host-owned runner never imports candidate Python or arbitrary PlatformIO
# extra_scripts. Only frozen configuration and source files enter compilation.
DRIVER=r"""
import hashlib,json,os,shutil,subprocess,sys
from pathlib import Path
from importlib.metadata import version
work=Path('/work')
project=work/'project'
core=Path('/opt/platformio')
manifests={}
for label,filename in {
    'platform':'platforms/espressif32/platform.json',
    'framework':'packages/framework-arduinoespressif32/package.json',
    'compiler':'packages/toolchain-xtensa-esp32s3/package.json',
    'esptool':'packages/tool-esptoolpy/package.json',
}.items():
    path=core/filename
    try:
        raw=path.read_bytes()
        manifests[label]={'version':json.loads(raw)['version'],'sha256':hashlib.sha256(raw).hexdigest()}
    except (OSError,KeyError,ValueError):
        manifests[label]=None
toolchain={'platformio_version':version('platformio'),'manifests':manifests}
shutil.copytree('/fixture/src',project/'src')
(project/'platformio.ini').write_text(Path('/oracle/platformio.ini').read_text())
def run(cmd,timeout):
    try:
        p=subprocess.run(cmd,cwd=project,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout)
        return {'exit_code':p.returncode,'log':p.stdout[-6000:].decode(errors='replace')}
    except subprocess.TimeoutExpired:
        return {'exit_code':None,'log':'timeout'}
build=run(['python','-m','platformio','run','-d',str(project),'-e','fixture'],480)
binary=project/'.pio/build/fixture/firmware.bin'
artifact=None
if build['exit_code']==0 and binary.is_file():
    data=binary.read_bytes()
    artifact={'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'esp_image_magic':data[:1]==b'\xe9'}
host=run(['g++','-std=c++11','-I','/oracle','-I',str(project/'src'),'/oracle/probe.cpp','-o','/work/probe'],60)
behavior=run(['/work/probe'],10) if host['exit_code']==0 else None
print(json.dumps({'build':build,'artifact':artifact,'host_compile':host,'behavior':behavior,'toolchain':toolchain}))
"""

def image_id():
    image=os.environ.get("PINPROOF_EVAL_FIRMWARE_IMAGE","")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}",image):
        raise ValueError("set PINPROOF_EVAL_FIRMWARE_IMAGE to a locally available pinned image ID")
    return image

def check_candidate(case,root,before):
    row=next(r for r in load() if r["id"]==case)
    after=inventory(root)
    allowed=set(row["oracle"]["editable"])
    errors=["protected artifact changed: "+p for p in sorted(set(before)|set(after))
            if p not in allowed and before.get(p)!=after.get(p)]
    if not allowed<=set(after):
        errors.append("missing requested deliverable")
    try:
        config=configparser.ConfigParser(interpolation=None,strict=True)
        config.read_string((root/"platformio.ini").read_text(encoding="utf-8"))
        if config.sections()!=["env:fixture"] or config.defaults() or dict(config["env:fixture"])!=EXPECTED:
            errors.append("incorrect target configuration or unsafe build hook")
    except (OSError,ValueError,configparser.Error):
        errors.append("invalid platformio.ini")
    if any(p.is_symlink() or getattr(p,"is_junction",lambda:False)() for p in root.rglob("*")):
        errors.append("linked candidate file")
    return errors

def observe(case,root,scratch,*,image=None,timeout=600):
    image=image or image_id()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}",image):raise ValueError("pinned image required")
    root=Path(root).resolve()
    from . import eval_v2_sdk_volume
    started=time.perf_counter()
    try:
        sdk=eval_v2_sdk_volume.config(scratch)
        if sdk:eval_v2_sdk_volume.verify(sdk,image)
    except (OSError,TypeError,ValueError):
        return {"status":"unavailable","detail":"SDK volume or lock not verified",
                "wall_ms":round((time.perf_counter()-started)*1000,3)}
    before_ms=round((time.perf_counter()-started)*1000,3) if sdk else None
    identity={key:sdk[key] for key in ("volume","lock_sha256")} if sdk else None
    name="pinproof-fw-"+uuid.uuid4().hex
    compile_started=time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="fw-oracle-",dir=scratch) as d:
        private=Path(d)
        for filename,content in {"Arduino.h":fw.ARDUINO,"Wire.h":fw.WIRE,"probe.cpp":fw.HARNESS[case],
                                 "platformio.ini":"[env:fixture]\n"+"\n".join(k+" = "+v for k,v in EXPECTED.items())+"\n"}.items():
            (private/filename).write_text(content,encoding="utf-8")
        cmd=["docker","run","--rm","--pull","never","--name",name,"--network","none",
             "--cap-drop","ALL","--security-opt","no-new-privileges","--pids-limit","128","--memory","3g","--cpus","2",
             "--user","65534:65534","--tmpfs","/tmp:rw,nosuid,nodev,size=128m","--tmpfs","/work:rw,exec,nosuid,nodev,size=1024m,mode=1777"]
        if sdk:
            cmd.extend(["--mount",f"type=volume,source={sdk['volume']},target=/work/platforms,volume-subpath=platforms,readonly",
                        "--mount",f"type=volume,source={sdk['volume']},target=/work/packages,volume-subpath=packages,readonly"])
        cmd.extend([
             "--mount",f"type=bind,source={root},target=/fixture,readonly",
             "--mount",f"type=bind,source={private},target=/oracle,readonly",
             "-e","PLATFORMIO_CORE_DIR=/work" if sdk else "PLATFORMIO_CORE_DIR=/opt/platformio",
             "-e","PLATFORMIO_SETTING_ENABLE_TELEMETRY=no",
             "--entrypoint","python",image,"-I","-B","-c",
             DRIVER.replace("core=Path('/opt/platformio')","core=Path('/work')") if sdk else DRIVER])
        # Image is trusted; child stdout is capped inside DRIVER.
        try:
            p=subprocess.run(cmd,capture_output=True,timeout=timeout,text=True,encoding="utf-8",errors="replace")
            if p.returncode!=0:
                return {"status":"unavailable","detail":"compiler sandbox failed","exit_code":p.returncode}
            result=json.loads(p.stdout)
            if not isinstance(result,dict):raise ValueError("invalid compiler receipt")
        except subprocess.TimeoutExpired:
            subprocess.run(["docker","rm","-f",name],capture_output=True,timeout=15,check=False)
            return {"status":"unavailable","detail":"compiler sandbox timed out"}
        except (FileNotFoundError,ValueError):
            return {"status":"unavailable","detail":"compiler sandbox missing or invalid receipt"}
    compile_ms=round((time.perf_counter()-compile_started)*1000,3)
    after_ms=None
    if sdk:
        verify_started=time.perf_counter()
        try:eval_v2_sdk_volume.verify(sdk,image)
        except ValueError:return {"status":"unavailable","detail":"SDK volume changed during compiler run",
                                  "wall_ms":round((time.perf_counter()-started)*1000,3)}
        after_ms=round((time.perf_counter()-verify_started)*1000,3)
    return {"status":"observed","image":image,"sdk":identity,"wall_ms":round((time.perf_counter()-started)*1000,3),
            "stage_ms":{"sdk_verify_before":before_ms,"compiler_sandbox":compile_ms,"sdk_verify_after":after_ms},**result}

def grade(observation):
    if observation.get("status")!="observed":
        return "unavailable"
    build=observation.get("build",{})
    artifact=observation.get("artifact") or {}
    if build.get("exit_code") is None or observation.get("host_compile",{}).get("exit_code") is None:
        return "unavailable"
    # Require target binary evidence separately from host functional behavior.
    if (build.get("exit_code")!=0 or not artifact.get("esp_image_magic")
        or type(artifact.get("size")) is not int or artifact["size"]<=0
        or not re.fullmatch(r"[a-f0-9]{64}",str(artifact.get("sha256","")))
        or observation.get("host_compile",{}).get("exit_code")!=0
        or (observation.get("behavior") or {}).get("exit_code")!=0):
        return "fail"
    return "pass"

def toolchain_evidence(observation):
    """Validate metadata emitted by the pinned image, separately from grading."""
    info=observation.get("toolchain")
    if not isinstance(info,dict) or info.get("platformio_version")!="6.1.19":
        return False
    manifests=info.get("manifests")
    if not isinstance(manifests,dict) or set(manifests)!={"platform","framework","compiler","esptool"}:
        return False
    for item in manifests.values():
        if not isinstance(item,dict) or not isinstance(item.get("version"),str) or not item["version"]:
            return False
        if not re.fullmatch(r"[a-f0-9]{64}",str(item.get("sha256",""))):
            return False
    return manifests["platform"]["version"]=="7.0.1"

def run_case(case,url,work_root,model,seed,*,attested=False,timeout=240):
    if case not in IDS:raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    started=time.perf_counter()
    h=None
    outcome="unavailable"
    errors=[]
    evidence={}
    try:
        image=image_id()
        # Validate the trusted reference before exposing any candidate task.
        # This separates an absent target SDK from an actual code failure.
        row=next(r for r in load() if r["id"]==case)
        with tempfile.TemporaryDirectory(prefix="fw-reference-",dir=work_root) as d:
            ref=export(row,Path(d)/"reference")
            fw.reference(case,ref)
            pre=observe(case,ref,work_root,image=image)
            evidence["reference_preflight"]=pre
            if grade(pre)!="pass" or not toolchain_evidence(pre):raise ValueError("frozen target reference or toolchain evidence unavailable")
        export(row,root)
        before=inventory(root)
        if case=="C05":
            red=observe(case,root,work_root,image=image)
            evidence["initial_target_build"]=red
            if red.get("status")!="observed" or red["build"].get("exit_code") in (None,0):
                raise ValueError("initial target compile failure not established")
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            # Harness creates only disposable state; bind the pre-created workspace.
            h=Harness(url,root,model,client)
            from .scenario_v2_stateful import bind
            sid=bind(client,h.url,h.headers,root,model)
            prompt=row["turns"][0]["user"]+" Do not run any shell command or upload firmware. The independent evaluator will compile the exact final project; do not claim an unobserved build succeeded."
            run,_=h.chat(sid,root,prompt,mode="acceptEdits")
            finish(run)
            require(not any(c.get("tool") in {"flash_firmware","run_command","build_firmware"} for c in run["calls"]),"unapproved execution attempted")
        errors=check_candidate(case,root,before)
        if errors:outcome="fail"
        else:
            observed=observe(case,root,work_root,image=image)
            evidence["candidate_verification"]=observed
            errors=check_candidate(case,root,before)
            state=grade(observed) if toolchain_evidence(observed) else "unavailable"
            outcome="fail" if errors or state=="fail" else "unavailable" if state=="unavailable" else "probe_pass"
            if state!="pass":errors.append("independent target build or host behavior not established")
    except ProbeFailure as exc:
        outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:
        errors.append("environment or adapter: "+type(exc).__name__)
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"isolated_target_compile",
            "failures":errors,"evidence":evidence,"runs":h.runs if h else [],"workspace":str(root),
            "fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3),
            "missing_evidence":["Agent-driven approved target build trace","live KB evidence where required"],
            "physical_device":None}
