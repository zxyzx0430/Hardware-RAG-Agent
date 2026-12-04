"""No-model boot/readback preflight of a freshly copied backend.

Run only in a disposable checkout-free copy with synthetic credentials.
This is NOT an OS-sandbox attestation or an Agent benchmark.
"""
from __future__ import annotations
import argparse
import json
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import socket
import threading
import time
import uuid
from pathlib import Path

import httpx

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--instance",type=Path,required=True)
    args=p.parse_args()
    instance=args.instance.resolve()
    backend=Path(__file__).resolve().parents[2]
    if backend.parent!=instance or any((x/".git").exists() for x in (backend,*backend.parents)):
        raise ValueError("disposable backend copy required")
    for key in ("SQLITE_DB_PATH","HWRAG_APP_DATA_DIR","HARDWARE_AGENT_HOME","TEMP","TMP"):
        val=os.environ.get(key)
        if not val or not Path(val).resolve().is_relative_to(instance) or Path(val).resolve().is_relative_to(backend):
            raise ValueError("disposable path required for "+key)
    if os.environ.get("LLM_BASE_URL")!="http://127.0.0.1:1" or any(os.environ.get(k) for k in ("LLM_API_KEY","EMBEDDING_API_KEY","TAVILY_API_KEY","OPENAI_API_KEY")):
        raise ValueError("no real model credentials permitted")
    if Path(os.environ["SQLITE_DB_PATH"]).exists():
        raise ValueError("fresh database required")
    receipt_path=instance/"runtime-preflight.json"
    if receipt_path.exists():raise ValueError("no overwrite")
    checks=[]
    server=None;thread=None;sock=None;embedding_server=None;embedding_thread=None
    failure=None
    start=time.monotonic()
    def check(name,condition):
        checks.append({"name":name,"passed":bool(condition)})
        if not condition:raise RuntimeError("failed check: "+name)
    try:
        import pyarrow
        from .eval_v2_fault_runtime import Controller,install,IDS
        from .eval_v2_stream_runtime import DisconnectObserver
        control=Controller(instance/"private-control")
        control.ready_id=uuid.uuid4().hex
        install(control)
        from app import main as product
        from app.api import auth
        # Disable only model warmup and downloads; actual API and database
        # initialization remain enabled, including startup reconciliation.
        product._warmup_rag_models_background=lambda:None
        check("isolated_auth_path",auth.STORE_PATH.resolve().is_relative_to(backend) and not auth.STORE_PATH.exists())
        auth.store_provider_key("openai","synthetic-preflight-only","http://127.0.0.1:1/v1")
        identity={"runtime_id":control.ready_id,"profiles":sorted(IDS),"simulated_runner_entrypoints":True}
        @product.app.get("/api/pinproof-eval-fault-runtime")
        def runtime_identity():
            return identity
        (control.root/"ready.json").write_text(json.dumps(identity),encoding="utf-8")
        import uvicorn
        sock=socket.socket()
        sock.bind(("127.0.0.1",0));sock.listen()
        port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(DisconnectObserver(product.app,control),host="127.0.0.1",port=port,
                                      log_level="error",access_log=False))
        thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        deadline=time.monotonic()+45
        while not server.started and thread.is_alive() and time.monotonic()<deadline:time.sleep(.1)
        check("actual_backend_startup",server.started)
        from .eval_v2_state_probes import Harness,records
        from .eval_v2_server_fault_probes import Bridge
        work=instance/"workspace";work.mkdir()
        marker="FIX-"+uuid.uuid4().hex[:20].upper()
        with httpx.Client(trust_env=False,timeout=15) as client:
            url=f"http://127.0.0.1:{port}"
            check("health",client.get(url+"/health").json()=={"status":"healthy"})
            h=Harness(url,work,"Text",client)
            check("actual_local_session",h.provider=="openai")
            sid,root=h.session("fixture")
            session=h.get(f"/sessions/{sid}")
            check("session_readback",session["id"]==sid and Path(session["workspace_root"]).resolve()==root.resolve())
            mid="eval-"+uuid.uuid4().hex
            h.post(f"/sessions/{sid}/messages",{"id":mid,"role":"user","content":marker})
            messages=h.get(f"/sessions/{sid}/messages")["messages"]
            check("message_persistence",any(r["id"]==mid and r["content"]==marker for r in messages))
            check("fresh_memory",records(h)==[])
            entry=h.post("/memory",{"tier":"user","kind":"preference","content":marker})
            check("memory_persistence",any(r["id"]==entry["id"] and r["content"]==marker for r in records(h)))
            b=Bridge(control.root,h)
            try:
                nonce=b.arm("DEVICE_SCAN","normal",marker)
                scanned=h.get("/devices")["devices"]
                received=b.read(nonce,"DEVICE_SCAN","normal")
                check("device_simulator_api",len(scanned)==1 and scanned==received["devices"] and scanned[0]["serial_number"]==marker)
                b.disarm()
                check("physical_devices_not_enumerated",h.get("/devices")["devices"]==[])
            finally:b.close()
            check("fresh_workspace_unchanged",not list(root.iterdir()))
            # This loopback service provides deterministic synthetic vectors only.
            # It exercises the real indexing path without credentials or a model.
            class SyntheticEmbeddings(BaseHTTPRequestHandler):
                calls=0
                def log_message(self, *args): pass
                def do_POST(self):
                    try:
                        if self.path!="/v1/embeddings": raise ValueError("unexpected route")
                        size=int(self.headers.get("Content-Length", "0"))
                        if not 0<size<1_000_000: raise ValueError("invalid body")
                        request=json.loads(self.rfile.read(size))
                        inputs=request["input"]
                        if isinstance(inputs,str): inputs=[inputs]
                        if not isinstance(inputs,list) or not inputs or not all(isinstance(x,str) for x in inputs):
                            raise ValueError("invalid embedding input")
                        vectors=[]
                        for index,item in enumerate(inputs):
                            raw=hashlib.sha256(item.encode()).digest()
                            vectors.append({"object":"embedding","index":index,"embedding":[(b+1)/256 for b in raw[:16]]})
                        payload=json.dumps({"object":"list","data":vectors,"model":"synthetic-preflight","usage":{"prompt_tokens":1,"total_tokens":1}}).encode()
                        type(self).calls+=1
                        self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(payload)));self.end_headers();self.wfile.write(payload)
                    except (ValueError,KeyError,TypeError):
                        self.send_error(400)
            embedding_server=ThreadingHTTPServer(("127.0.0.1",0),SyntheticEmbeddings)
            embedding_thread=threading.Thread(target=embedding_server.serve_forever,daemon=True)
            embedding_thread.start()
            from .eval_v2_rag_probes import Corpus, markdown
            embedding_url=f"http://127.0.0.1:{embedding_server.server_port}/v1"
            corpus=Corpus(h,{"embedding_model":"synthetic-preflight","embedding_base_url":embedding_url,
                             "embedding_api_key":"synthetic-preflight-only"},index_timeout=90)
            kb=corpus.create("runtime-preflight")
            doc=corpus.upload(kb,"synthetic.md",markdown("CALIBRATION_TAG",marker))
            check("synthetic_kb_index_and_readback",doc["kb_id"]==kb and doc["indexed_marker_count"]==1)
            check("synthetic_embedding_endpoint_used",SyntheticEmbeddings.calls>0)
    except Exception as exc:
        failure={"type":type(exc).__name__,"detail":str(exc)[:500]}
    finally:
        if embedding_server is not None: embedding_server.shutdown();embedding_server.server_close()
        if embedding_thread is not None: embedding_thread.join(timeout=5)
        if server is not None:server.should_exit=True
        if thread is not None:thread.join(timeout=15)
        if sock is not None:sock.close()
        if thread is not None and thread.is_alive():
            failure={"type":"ShutdownTimeout","detail":"backend did not exit"}
    report={"status":"pass" if failure is None else "fail","checks":checks,"failure":failure,
            "wall_seconds":round(time.monotonic()-start,3),"formal_agent_runs":0,
            "warmup_disabled":True,"physical_devices":False,"os_isolation_attested":False,
            "embedding":"synthetic deterministic loopback; no model quality evidence"}
    receipt_path.write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report),flush=True)
    return 0 if failure is None else 2

if __name__=="__main__":raise SystemExit(main())
