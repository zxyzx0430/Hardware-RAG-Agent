"""Reusable no-model preflight launcher; the copied instance is disposable."""
from __future__ import annotations
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from . import golden

ALLOWED={"SYSTEMROOT","WINDIR","PATH","PATHEXT","COMSPEC","SYSTEMDRIVE",
         "PROCESSOR_ARCHITECTURE","NUMBER_OF_PROCESSORS"}
EVAL_KEYS={"TEMP","TMP","TMPDIR","HWRAG_APP_DATA_DIR","HARDWARE_AGENT_HOME","SQLITE_DB_PATH",
           "AGENT_CHECKPOINTER_TYPE","PYTHONDONTWRITEBYTECODE","HF_HUB_OFFLINE","TRANSFORMERS_OFFLINE",
           "ANONYMIZED_TELEMETRY","PYTEST_DISABLE_PLUGIN_AUTOLOAD",
           "LLM_BASE_URL","LLM_API_KEY","EMBEDDING_API_KEY","TAVILY_API_KEY"}


def clean_env(root):
    inherited=golden._runtime_env(root)
    env={k:v for k,v in inherited.items() if k.upper() in ALLOWED or k in EVAL_KEYS}
    for key in ("HOME","USERPROFILE","APPDATA","LOCALAPPDATA","HF_HOME","PLATFORMIO_CORE_DIR",
                "TORCHINDUCTOR_CACHE_DIR","XDG_CACHE_HOME"):
        folder=root/key.lower()
        folder.mkdir()
        env[key]=str(folder)
    env.update(LOGNAME="pinproof-eval",USER="pinproof-eval",OMP_NUM_THREADS="1",OPENBLAS_NUM_THREADS="1",
               NO_PROXY="127.0.0.1,localhost,::1",no_proxy="127.0.0.1,localhost,::1")
    return env


REQUIRED_CHECKS=frozenset({"isolated_auth_path","actual_backend_startup","health","actual_local_session",
    "session_readback","message_persistence","fresh_memory","memory_persistence","device_simulator_api",
    "physical_devices_not_enumerated","fresh_workspace_unchanged","synthetic_kb_index_and_readback",
    "synthetic_embedding_endpoint_used"})


def valid_receipt(report, exit_code):
    """Reject incomplete, duplicate or failed preflight evidence."""
    checks=report.get("checks")
    if not isinstance(checks,list) or any(not isinstance(x,dict) for x in checks): return False
    names=[x.get("name") for x in checks]
    if not all(isinstance(name,str) for name in names): return False
    return (exit_code==0 and report.get("status")=="pass" and len(names)==len(REQUIRED_CHECKS)
            and set(names)==REQUIRED_CHECKS and all(x.get("passed") is True for x in checks)
            and report.get("formal_agent_runs")==0 and report.get("os_isolation_attested") is False
            and report.get("physical_devices") is False
            and report.get("embedding")=="synthetic deterministic loopback; no model quality evidence")


def run(scratch,timeout=180):
    scratch=Path(scratch).resolve()
    if scratch.is_relative_to(golden.ROOT):
        raise ValueError("runtime preflight scratch must be outside checkout")
    scratch.mkdir(parents=True,exist_ok=True)
    root=Path(tempfile.mkdtemp(prefix="pinproof-runtime-preflight-",dir=scratch))
    env=clean_env(root)
    backend=golden._copy_isolated_backend(root)
    log=root/"runtime-preflight.log"
    try:
        with log.open("wb") as output:
            proc=subprocess.run([sys.executable,"-B","-m","tests.agent_eval.eval_v2_runtime_preflight","--instance",str(root)],
                                cwd=backend,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=timeout)
        receipt=root/"runtime-preflight.json"
        if not receipt.is_file():raise ValueError("backend did not emit a receipt")
        report=json.loads(receipt.read_text(encoding="utf-8"))
        if not valid_receipt(report,proc.returncode):
            report["status"]="fail"
        report["exit_code"]=proc.returncode
    except (subprocess.TimeoutExpired,OSError,ValueError) as exc:
        report={"status":"unavailable","failure":type(exc).__name__,"formal_agent_runs":0,"os_isolation_attested":False}
    report.update(instance=str(root),log=str(log))
    return report
